"""Active-active KeyUp cluster (docs/cluster.md).

Every server ("node") runs the full call router and takes its own edges, phones and consoles. Nodes
are linked in a full mesh:

  * control link: one authenticated WebSocket per pair of nodes (/cluster/ws), for heartbeats,
    elections and call/data events (call start / re-key / hang / end, affiliations, site moves,
    config changes, draining); finished recordings are copied over HTTP (/cluster/recording);
  * voice: every call is simulcast to every other node as UDP voice frames on the voice port, in the
    codec it was received in (each node transcodes for its own endpoints).

In production the mesh runs inside WireGuard (each node has a hub address, 10.77.0.1 for node 1 and
10.77.255.N for node N), so links are encrypted and the source address of a voice frame identifies its
node. The control link additionally proves the cluster secret (HMAC).

Floor control is optimistic: a node grants a call at once and tells the others. If two nodes grant the
same talkgroup at the same moment, every node resolves it the same way -- higher priority wins, then
the earlier start, then the lower node number -- and the loser's talker is preempted. A network split
leaves each side working on its own; they merge when the link returns.

Database: each full node has its own PostgreSQL. One is the primary (all writes); the others are
streaming replicas used for reads. The primary is chosen by majority vote with an increasing epoch.
If the primary is gone for CLUSTER_FAILOVER_AFTER_S, the reachable full node with the most replicated
data asks the others for votes; with a majority it promotes its replica and the others follow it. A
primary that loses sight of the majority makes its database read-only (fencing), so a split can
never produce two writable databases; writes wait in the router's queue until a primary is back. An
old primary that returns is rewound into a replica of the new one. Witness nodes vote but hold no
database; with two sites, a small witness at a third place lets either site take over.
"""
from __future__ import annotations

import asyncio
import base64
import datetime as dt
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from dataclasses import dataclass, field

from sqlalchemy import text
from sqlalchemy.engine import make_url

from ..config import settings
from ..db import engine as local_engine, read_scope, session_scope, set_primary, set_primary_healthy
from ..models import ClusterJoinToken, ClusterNode, now
from .events import bus

log = logging.getLogger("cluster")

HEARTBEAT_S = 1.0
PEER_TIMEOUT_S = 5.0          # no message for this long: the peer is down
FENCE_AFTER_S = 5.0           # primary without a majority for this long: read-only
VOTE_WAIT_S = 3.0
MAX_NODES = 120               # call ids carry the node number in their top 7 bits
SIM_LATENCY_S = float(os.getenv("CLUSTER_SIM_LATENCY_MS", "0")) / 1000   # lab: one-way control-link delay


def hub_ip(index: int) -> str:
    """WireGuard hub address of a node: node 1 keeps the single-server address."""
    return "10.77.0.1" if index == 1 else f"10.77.255.{index}"


def lsn_int(lsn: str | None) -> int:
    if not lsn:
        return -1
    hi, lo = lsn.split("/")
    return (int(hi, 16) << 32) | int(lo, 16)


def sign(secret: str, *parts) -> str:
    return hmac.new(secret.encode(), ":".join(str(p) for p in parts).encode(), hashlib.sha256).hexdigest()


@dataclass
class Peer:
    index: int
    info: dict
    send_q: asyncio.Queue | None = None
    up: bool = False
    last_rx: float = 0.0
    rtt_ms: float = 0.0
    hb: dict = field(default_factory=dict)
    link_task: asyncio.Task | None = None
    link_id: int = 0

    @property
    def name(self) -> str:
        return self.info.get("name", f"node {self.index}")

    @property
    def mesh_host(self) -> str:
        return self.info.get("mesh_host") or hub_ip(self.index)

    @property
    def voice_addr(self) -> tuple[str, int]:
        return self.mesh_host, int(self.info.get("voice_port") or 50000)

    @property
    def base_url(self) -> str:
        return f"http://{self.mesh_host}:{int(self.info.get('http_port') or 8080)}"


class Cluster:
    def __init__(self):
        self.enabled = settings.cluster_enabled
        self.role = settings.cluster_role
        self.dir = os.path.join(settings.data_dir, "cluster")
        self.ident: dict = {}
        self.index = 0
        self.secret = ""
        self.peers: dict[int, Peer] = {}
        self.voice_peers: dict[tuple[str, int], int] = {}
        self.ctl = None          # CallController
        self.wg = None           # WireGuardManager
        self.on_changed = None   # async callback: configuration changed on another node
        self.epoch = 0
        self.primary = 0
        self.voted_epoch = 0
        self.fenced = False
        self.pg = {"ok": False, "recovery": None, "lsn": None, "error": ""}
        self.no_quorum_since: float | None = None
        self.primary_lost_since: float | None = None
        self.started = time.time()
        self.events: list[dict] = []
        self._votes: dict[int, set[int]] = {}
        self._link_ids = 0
        self.loop: asyncio.AbstractEventLoop | None = None
        self.stats = {"voice_tx": 0, "voice_rx": 0, "elections": 0, "promotions": 0}

    # ================================================================ identity
    @property
    def is_witness(self) -> bool:
        return self.role == "witness"

    def _ident_path(self) -> str:
        return os.path.join(self.dir, "identity.json")

    def load_identity(self) -> bool:
        try:
            with open(self._ident_path()) as f:
                self.ident = json.load(f)
        except (OSError, ValueError):
            return False
        self.index, self.secret = int(self.ident["index"]), self.ident["secret"]
        self.role = self.ident.get("role", self.role)
        self.epoch = int(self.ident.get("epoch", 0))
        self.primary = int(self.ident.get("primary", 0))
        self.voted_epoch = int(self.ident.get("voted_epoch", 0))
        return True

    def save_identity(self) -> None:
        os.makedirs(self.dir, exist_ok=True)
        self.ident.update(index=self.index, secret=self.secret, role=self.role, epoch=self.epoch,
                          primary=self.primary, voted_epoch=self.voted_epoch,
                          nodes=[p.info for p in self.peers.values()] + [self.my_info()])
        tmp = self._ident_path() + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.ident, f, indent=1)
        os.chmod(tmp, 0o600)
        os.replace(tmp, self._ident_path())

    def my_info(self) -> dict:
        wg_pub = self.wg.public_key if self.wg else ""
        return {"index": self.index, "name": settings.node_name, "role": self.role, "voter": True, "enabled": True,
                "mesh_host": settings.node_mesh_host or hub_ip(self.index), "http_port": settings.http_port,
                "voice_port": settings.voice_port, "pg_port": settings.pg_port,
                "public_url": settings.node_public_url or settings.public_url, "wg_public_key": wg_pub,
                "wg_endpoint": settings.node_wg_endpoint or settings.wg_endpoint}

    # ================================================================ startup
    async def start(self) -> None:
        """Become node 1 of a new cluster, join one (CLUSTER_JOIN_URL), or resume. Before the database."""
        if not self.enabled:
            return
        self.loop = asyncio.get_running_loop()
        if not self.load_identity():
            if settings.cluster_join_url:
                await self.join(settings.cluster_join_url, settings.cluster_join_token)
            else:
                self.index, self.secret, self.epoch, self.primary = 1, secrets.token_hex(32), 1, 1
                self.save_identity()
                log.info("started a new cluster as node 1 (%s)", settings.node_name)
        for n in self.ident.get("nodes", []):
            if int(n["index"]) != self.index:
                self._add_peer(n)
        self.point_writes()
        log.info("cluster node %d (%s, %s): epoch %d, primary node %d, %d peers", self.index, settings.node_name,
                 self.role, self.epoch, self.primary, len(self.peers))

    def register_self(self) -> None:
        """Record this node in the cluster table (on the primary; retried by the caller)."""
        info = self.my_info()
        with session_scope() as db:
            row = db.get(ClusterNode, self.index)
            if row is None:
                row = ClusterNode(index=self.index, name=info["name"])
                db.add(row)
            for k in ("name", "role", "mesh_host", "http_port", "voice_port", "pg_port", "public_url",
                      "wg_public_key", "wg_endpoint"):
                setattr(row, k, info[k])
            row.enabled = True

    async def join(self, url: str, token: str) -> None:
        """Join an existing cluster with a one-time token from its web UI (Cluster -> Add server)."""
        import httpx
        body = self.my_info()
        body.update(token=token)
        verify = os.getenv("CLUSTER_TLS_VERIFY", "true").lower() != "false"
        for attempt in range(1000):
            try:
                async with httpx.AsyncClient(timeout=15, verify=verify) as http:
                    r = await http.post(url.rstrip("/") + "/api/cluster/join", json=body)
                if r.status_code == 200:
                    d = r.json()
                    break
                raise SystemExit(f"joining the cluster failed: {r.status_code} {r.text}")
            except (OSError, httpx.HTTPError) as e:
                log.warning("cannot reach %s to join the cluster (%s); retrying", url, e)
                await asyncio.sleep(min(30, 2 + attempt))
        self.index, self.secret = int(d["index"]), d["secret"]
        self.epoch, self.primary = int(d["epoch"]), int(d["primary"])
        self.role = d.get("role", self.role)
        self.ident = {"db": d.get("db", {})}
        for n in d["nodes"]:
            self._add_peer(n)
        self.save_identity()
        log.info("joined the cluster as node %d; primary database on node %d", self.index, self.primary)

    # ---------------------------------------------------------------- join tokens (API)
    @staticmethod
    def new_join_token(role: str = "full", hours: float = 24, note: str = "") -> str:
        tok = secrets.token_urlsafe(24)
        with session_scope() as db:
            db.add(ClusterJoinToken(token_hash=hashlib.sha256(tok.encode()).hexdigest(), role=role, note=note,
                                    expires_at=now() + dt.timedelta(hours=hours)))
        return tok

    def accept_join(self, body: dict) -> dict:
        """POST /api/cluster/join from a new server. Returns its identity, or raises ValueError."""
        if not self.enabled:
            raise ValueError("clustering is not enabled on this server")
        h = hashlib.sha256(str(body.get("token", "")).encode()).hexdigest()
        with session_scope() as db:
            tok = db.query(ClusterJoinToken).filter_by(token_hash=h, used=False).first()
            if not tok or tok.expires_at < now():
                raise ValueError("invalid or expired join token")
            used = {n.index for n in db.query(ClusterNode).all()} | {self.index} | set(self.peers)
            index = next(i for i in range(2, MAX_NODES + 1) if i not in used)
            tok.used = True
            row = ClusterNode(index=index, name=str(body.get("name") or f"node{index}")[:64], role=tok.role,
                              voter=True, enabled=True, mesh_host=str(body.get("mesh_host") or hub_ip(index))[:128],
                              http_port=int(body.get("http_port") or 8080),
                              voice_port=int(body.get("voice_port") or 50000),
                              pg_port=int(body.get("pg_port") or 5432),
                              public_url=str(body.get("public_url") or "")[:256],
                              wg_public_key=str(body.get("wg_public_key") or "")[:64],
                              wg_endpoint=str(body.get("wg_endpoint") or "")[:160])
            if not row.mesh_host or row.mesh_host == hub_ip(0):
                row.mesh_host = hub_ip(index)
            db.add(row)
            db.flush()
            info = row.to_dict()
            nodes = [n.to_dict() for n in db.query(ClusterNode).filter(ClusterNode.enabled.is_(True)).all()]
        if not any(n["index"] == self.index for n in nodes):
            nodes.append(self.my_info())
        for p in self.peers.values():
            if not any(n["index"] == p.index for n in nodes):
                nodes.append(p.info)
        self._add_peer(info)
        self.save_identity()
        bus.publish("cluster", event="joined", node=index, name=info["name"])
        self.broadcast({"t": "nodes", "node": info})
        u = make_url(settings.database_url)
        return {"index": index, "secret": self.secret, "epoch": self.epoch, "primary": self.primary,
                "role": info["role"], "nodes": nodes,
                "db": {"user": u.username, "password": u.password, "database": u.database}}

    # ================================================================ peers
    def _add_peer(self, info: dict) -> Peer | None:
        idx = int(info["index"])
        if idx == self.index or not info.get("enabled", True):
            return None
        p = self.peers.get(idx)
        if p is None:
            p = self.peers[idx] = Peer(idx, dict(info))
        else:
            p.info.update(info)
        self._index_voice()
        if self.wg is not None and info.get("wg_public_key"):
            try:
                self.wg.add_node_peer(info["wg_public_key"], p.mesh_host, info.get("wg_endpoint", ""))
            except Exception as e:
                log.warning("WireGuard peer for node %d: %s", idx, e)
        if self.ctl is not None:
            self.ctl.add_peer_node(p)
        return p

    def _index_voice(self) -> None:
        self.voice_peers = {p.voice_addr: i for i, p in self.peers.items()}

    def refresh_nodes(self) -> None:
        """Re-read the node table (after a join / removal anywhere in the cluster)."""
        try:
            with read_scope() as db:
                rows = [n.to_dict() for n in db.query(ClusterNode).all()]
        except Exception as e:
            log.debug("node table not readable yet: %s", e)
            return
        for n in rows:
            if n["index"] == self.index:
                continue
            if n["enabled"]:
                self._add_peer(n)
            elif n["index"] in self.peers:
                self._drop_peer(n["index"])
        self.save_identity()

    def _drop_peer(self, idx: int) -> None:
        p = self.peers.pop(idx, None)
        if p and p.link_task:
            p.link_task.cancel()
        self._index_voice()
        if p and self.wg is not None and p.info.get("wg_public_key"):
            try:
                self.wg.remove_peer(p.info["wg_public_key"])
            except Exception:
                pass
        if self.ctl is not None and self.loop is not None:
            self.loop.call_soon_threadsafe(lambda: self.loop.create_task(self.ctl.remove_peer_node(idx)))

    def up_peers(self) -> list[Peer]:
        return [p for p in self.peers.values() if p.up]

    # ---------------------------------------------------------------- links
    async def run(self) -> None:
        if not self.enabled:
            return
        tasks = [asyncio.create_task(self._dial_loop()), asyncio.create_task(self._heartbeat_loop())]
        if not self.is_witness:
            tasks.append(asyncio.create_task(self._ha_loop()))
            tasks.append(asyncio.create_task(self._nodes_loop()))
        try:
            await asyncio.gather(*tasks)
        finally:
            for t in tasks:
                t.cancel()

    async def _nodes_loop(self) -> None:
        registered = False
        while True:
            if not registered and self.primary_writable():
                try:
                    await asyncio.to_thread(self.register_self)
                    registered = True
                except Exception as e:
                    log.debug("cannot register this node yet: %s", e)
            await asyncio.to_thread(self.refresh_nodes)
            await asyncio.to_thread(self.sync_client_peers)
            await asyncio.sleep(15)

    def sync_client_peers(self) -> None:
        """Edges and consoles approved on any server get a tunnel peer on every server."""
        if self.wg is None or not self.wg.enabled:
            return
        from ..models import DispatchConsole, EdgeDevice
        try:
            with read_scope() as db:
                want = {d.wg_public_key: d.wg_ip for d in db.query(EdgeDevice).filter(EdgeDevice.status == "active")
                        if d.wg_public_key and d.wg_ip}
                want.update({c.wg_public_key: c.wg_ip for c in db.query(DispatchConsole)
                             if c.wg_public_key and c.wg_ip})
        except Exception:
            return
        have = self.wg.peer_status()
        for pub, ip in want.items():
            if pub not in have:
                try:
                    self.wg.add_peer(pub, ip)
                except Exception as e:
                    log.warning("tunnel peer %s: %s", ip, e)

    async def _dial_loop(self) -> None:
        """The lower-numbered node of each pair dials the other; the link is shared both ways."""
        import websockets
        while True:
            for p in list(self.peers.values()):
                if p.index > self.index and (p.link_task is None or p.link_task.done()):
                    p.link_task = asyncio.create_task(self._dial(p, websockets))
            await asyncio.sleep(1.0)

    async def _dial(self, p: Peer, websockets) -> None:
        url = p.base_url.replace("http", "ws", 1) + "/cluster/ws"
        try:
            async with websockets.connect(url, open_timeout=4, ping_interval=None, close_timeout=1,
                                          max_size=8 * 1024 * 1024) as ws:
                nonce = secrets.token_hex(8)
                ts = int(time.time())
                await ws.send(json.dumps({"t": "hello", "index": self.index, "ts": ts, "nonce": nonce,
                                          "mac": sign(self.secret, "hello", self.index, p.index, ts, nonce)}))
                ack = json.loads(await asyncio.wait_for(ws.recv(), 5))
                if ack.get("t") != "hello_ack" or not hmac.compare_digest(
                        ack.get("mac", ""), sign(self.secret, "ack", p.index, self.index, nonce)):
                    log.warning("node %d refused the cluster link (wrong cluster secret?)", p.index)
                    await asyncio.sleep(10)
                    return
                await self._serve_link(p, ws.send, ws.__aiter__())
        except (OSError, asyncio.TimeoutError) as e:
            log.debug("link to node %d: %s", p.index, e)
        except Exception as e:
            log.debug("link to node %d closed: %s", p.index, e)

    async def accept(self, ws) -> None:
        """/cluster/ws (FastAPI WebSocket) from a lower-numbered node."""
        await ws.accept()
        try:
            hello = json.loads(await asyncio.wait_for(ws.receive_text(), 5))
            idx = int(hello.get("index", 0))
            ok = (self.enabled and hello.get("t") == "hello" and abs(time.time() - int(hello.get("ts", 0))) < 120
                  and hmac.compare_digest(hello.get("mac", ""), sign(self.secret, "hello", idx, self.index,
                                                                      hello.get("ts"), hello.get("nonce"))))
        except Exception:
            ok, idx = False, 0
        if not ok:
            await ws.close(code=4003)
            return
        p = self.peers.get(idx)
        if p is None:   # joined a moment ago; its row may not have replicated here yet
            await asyncio.to_thread(self.refresh_nodes)
            p = self.peers.get(idx) or self._add_peer({"index": idx, "name": f"node {idx}", "enabled": True})
        await ws.send_text(json.dumps({"t": "hello_ack", "mac": sign(self.secret, "ack", self.index, idx,
                                                                       hello.get("nonce"))}))

        async def recv_iter():
            while True:
                yield await ws.receive_text()

        try:
            await self._serve_link(p, ws.send_text, recv_iter())
        except Exception:
            pass

    async def _serve_link(self, p: Peer, send, recv) -> None:
        self._link_ids += 1
        link_id = p.link_id = self._link_ids
        q: asyncio.Queue = asyncio.Queue(maxsize=5000)
        p.send_q, p.up, p.last_rx = q, True, time.time()
        log.info("cluster link to node %d (%s) up", p.index, p.name)
        bus.publish("cluster", event="link_up", node=p.index)
        self._note(f"link to node {p.index} up")

        async def pump():
            while True:
                await send(await q.get())

        pumper = asyncio.create_task(pump())
        q.put_nowait(json.dumps(self._heartbeat()))
        if self.ctl is not None:
            await self.ctl.peer_link_up(p.index)
        try:
            async for raw in recv:
                p.last_rx = time.time()
                try:
                    await self._on_message(p, json.loads(raw))
                except Exception:
                    log.exception("cluster message from node %d", p.index)
        finally:
            pumper.cancel()
            if p.link_id == link_id:
                await self._link_down(p)

    async def _link_down(self, p: Peer) -> None:
        if not p.up:
            return
        p.up, p.send_q = False, None
        log.warning("cluster link to node %d (%s) down", p.index, p.name)
        bus.publish("cluster", event="link_down", node=p.index)
        self._note(f"link to node {p.index} down")
        if self.ctl is not None:
            await self.ctl.peer_lost(p.index)

    def send(self, index: int, msg: dict) -> bool:
        """Queue a control message for a node. Safe from API threads too."""
        data = json.dumps(msg, default=str)
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if self.loop is not None and running is not self.loop:
            self.loop.call_soon_threadsafe(self._send_data, index, data)
            p = self.peers.get(index)
            return bool(p and p.up)
        return self._send_data(index, data)

    def _send_data(self, index: int, data: str) -> bool:
        p = self.peers.get(index)
        if not p or not p.up or p.send_q is None:
            return False
        if SIM_LATENCY_S:      # lab only: behave like a WAN link
            q = p.send_q
            asyncio.get_running_loop().call_later(SIM_LATENCY_S, lambda: q.full() or q.put_nowait(data))
            return True
        try:
            p.send_q.put_nowait(data)
            return True
        except asyncio.QueueFull:
            return False

    def broadcast(self, msg: dict) -> None:
        for i in list(self.peers):
            self.send(i, msg)

    def send_voice(self, index: int, data: bytes) -> None:
        p = self.peers.get(index)
        if p and p.up and self.ctl is not None and self.ctl.transport is not None:
            self.ctl.transport.sendto(data, p.voice_addr)
            self.stats["voice_tx"] += 1

    def voice_peer(self, addr: tuple[str, int]) -> int | None:
        return self.voice_peers.get(addr)

    # ---------------------------------------------------------------- messages
    async def _on_message(self, p: Peer, m: dict) -> None:
        t = m.get("t")
        if t == "hb":
            p.hb = m
            self.send(p.index, {"t": "hb_ack", "ts": m.get("ts")})
            self._learn_epoch(int(m.get("epoch", 0)), int(m.get("primary", 0)), p.index)
            if m.get("info"):
                p.info.update(m["info"])
                self._index_voice()
        elif t == "hb_ack":
            p.rtt_ms = round((time.time() - float(m.get("ts", time.time()))) * 1000, 1)
        elif t == "vote_req":
            self.send(p.index, {"t": "vote", "epoch": m["epoch"], "granted": self._grant_vote(p, m)})
        elif t == "vote":
            if m.get("granted") and int(m["epoch"]) in self._votes:
                self._votes[int(m["epoch"])].add(p.index)
        elif t == "new_primary":
            self._learn_epoch(int(m["epoch"]), int(m["primary"]), p.index)
        elif t == "nodes":
            if m.get("node"):
                self._add_peer(m["node"])
                self.save_identity()
            await asyncio.to_thread(self.refresh_nodes)
        elif t == "drain":
            self.set_draining(bool(m.get("on", True)))
            if m.get("on", True) and self.ctl is not None:
                self.ctl.drain_clients_soon()
        elif t == "changed":
            if self.on_changed:
                await asyncio.sleep(0.3)   # let the change replicate first
                await self.on_changed(from_peer=True)
            await asyncio.to_thread(self.sync_client_peers)
        elif self.ctl is not None:
            await self.ctl.on_cluster_message(p.index, m)

    # ================================================================ heartbeats + HA
    def load(self) -> dict:
        c = self.ctl
        if c is None:
            return {}
        legs = c.local_legs()
        return {"sites": len(c.sessions), "legs": len(legs), "calls": len(c.calls),
                "site_ids": sorted(c.sessions)}

    def _heartbeat(self) -> dict:
        return {"t": "hb", "ts": time.time(), "index": self.index, "epoch": self.epoch, "primary": self.primary,
                "role": self.role, "lsn": self.pg.get("lsn"), "recovery": self.pg.get("recovery"),
                "pg_ok": self.pg.get("ok"), "fenced": self.fenced, "quorum": self.have_quorum(),
                "load": self.load(), "draining": self._draining(), "info": self.my_info(),
                "uptime_s": round(time.time() - self.started)}

    def _draining(self) -> bool:
        return bool(self.ident.get("draining"))

    async def _heartbeat_loop(self) -> None:
        while True:
            hb = json.dumps(self._heartbeat(), default=str)
            t = time.time()
            for p in list(self.peers.values()):
                if p.up and p.send_q is not None:
                    try:
                        p.send_q.put_nowait(hb)
                    except asyncio.QueueFull:
                        pass
                    if t - p.last_rx > PEER_TIMEOUT_S:
                        await self._link_down(p)
                        if p.link_task:
                            p.link_task.cancel()
            await asyncio.sleep(HEARTBEAT_S)

    def voters(self) -> set[int]:
        v = {self.index}
        for i, p in self.peers.items():
            if p.info.get("voter", True) and p.info.get("enabled", True):
                v.add(i)
        return v

    def have_quorum(self) -> bool:
        voters = self.voters()
        seen = {self.index} | {p.index for p in self.up_peers()}
        return len(voters & seen) >= len(voters) // 2 + 1

    def primary_writable(self) -> bool:
        if not self.enabled:
            return True
        if self.primary == self.index:
            return not self.fenced and self.pg.get("ok") and self.pg.get("recovery") is False
        p = self.peers.get(self.primary)
        return bool(p and p.up and p.hb.get("pg_ok") and not p.hb.get("fenced"))

    def _learn_epoch(self, epoch: int, primary: int, via: int) -> None:
        if epoch < self.epoch or (epoch == self.epoch and primary == self.primary) or not primary:
            return
        if epoch == self.epoch and primary != self.primary:
            # same epoch, two claims: cannot happen with votes; keep the lower node and log it
            log.error("epoch %d claimed by nodes %d and %d", epoch, self.primary, primary)
            if primary > self.primary:
                return
        was_primary = self.primary == self.index
        log.warning("epoch %d: primary database is now node %d (learned from node %d)", epoch, primary, via)
        self._note(f"epoch {epoch}: primary is node {primary}")
        self.epoch, self.primary = epoch, primary
        self.save_identity()
        self.point_writes()
        bus.publish("cluster", event="new_primary", epoch=epoch, primary=primary)
        if not self.is_witness:
            asyncio.get_running_loop().create_task(self._follow(was_primary))

    async def _follow(self, was_primary: bool) -> None:
        """Make the local database replicate from the new primary."""
        p = self.peers.get(self.primary)
        if p is None:
            return
        host, port = p.mesh_host, int(p.info.get("pg_port") or 5432)
        if was_primary or self.pg.get("recovery") is False:
            await asyncio.to_thread(self._pg_fence, True)
            self.write_role("replica", host, port, action="rewind")
            log.warning("this node's database was primary: rewinding it into a replica of node %d", self.primary)
        else:
            self.write_role("replica", host, port)
            await asyncio.to_thread(self._pg_follow, host, port)

    def point_writes(self) -> None:
        if not self.enabled or self.is_witness:
            return
        if self.primary == self.index or self.primary not in self.peers:
            set_primary(None)
        else:
            p = self.peers[self.primary]
            set_primary(p.mesh_host, int(p.info.get("pg_port") or 5432))

    def _grant_vote(self, p: Peer, m: dict) -> bool:
        epoch = int(m["epoch"])
        if epoch <= self.voted_epoch or epoch <= self.epoch:
            return False
        if self.primary == self.index and self.primary_writable():
            return False                                   # I am the primary and fine
        cur = self.peers.get(self.primary)
        if cur is not None and cur.up and cur.index != p.index:
            return False                                   # I still see the primary
        if not self.is_witness and self.pg.get("recovery") and lsn_int(m.get("lsn")) < lsn_int(self.pg.get("lsn")):
            return False                                   # my replica has more data than the candidate
        self.voted_epoch = epoch
        self.save_identity()
        return True

    def _candidates(self) -> list[tuple[int, int]]:
        """(lsn, index) of full nodes that could become primary, best first."""
        out = []
        if self.pg.get("ok") and not self.is_witness:
            out.append((lsn_int(self.pg.get("lsn")), self.index))
        for p in self.up_peers():
            if p.info.get("role", "full") == "full" and p.hb.get("pg_ok") and p.index != self.primary:
                out.append((lsn_int(p.hb.get("lsn")), p.index))
        out.sort(key=lambda x: (-x[0], x[1]))
        return out

    async def _ha_loop(self) -> None:
        while True:
            await asyncio.sleep(1.0)
            try:
                self.pg = await asyncio.to_thread(self._pg_status)
                await self._ha_step()
                if self.primary == self.index:
                    set_primary_healthy(bool(self.pg.get("ok")))
                else:
                    p = self.peers.get(self.primary)
                    set_primary_healthy(bool(p and p.up and p.hb.get("pg_ok")))
            except Exception:
                log.exception("cluster HA step failed")

    async def _ha_step(self) -> None:
        t = time.time()
        quorum = self.have_quorum()
        if self.primary == self.index:
            if not self.pg.get("ok"):
                return
            if self.pg.get("recovery"):                    # told we are primary, database still a replica
                if quorum:
                    await self._promote_local()
                return
            if not quorum:
                self.no_quorum_since = self.no_quorum_since or t
                if not self.fenced and t - self.no_quorum_since > FENCE_AFTER_S:
                    await asyncio.to_thread(self._pg_fence, True)
                    log.error("lost the majority of the cluster: primary database is read-only until it returns")
                    self._note("fenced: no majority")
            else:
                self.no_quorum_since = None
                if self.fenced:
                    await asyncio.to_thread(self._pg_fence, False)
                    log.warning("majority back: primary database writable again")
                    self._note("unfenced")
            return
        # replica / unknown primary
        cur = self.peers.get(self.primary)
        primary_ok = cur is not None and cur.up and cur.hb.get("pg_ok") and not cur.hb.get("fenced")
        if primary_ok:
            self.primary_lost_since = None
            return
        self.primary_lost_since = self.primary_lost_since or t
        if t - self.primary_lost_since < settings.failover_after_s or not quorum:
            return
        cands = self._candidates()
        if not cands or cands[0][1] != self.index:
            return
        await self._run_election()

    async def _run_election(self) -> None:
        epoch = max(self.epoch, self.voted_epoch) + 1
        self.voted_epoch = epoch
        self.save_identity()
        self._votes[epoch] = {self.index}
        self.stats["elections"] += 1
        log.warning("primary database (node %d) lost: asking for votes to take over, epoch %d", self.primary, epoch)
        self.broadcast({"t": "vote_req", "epoch": epoch, "candidate": self.index, "lsn": self.pg.get("lsn")})
        deadline = time.time() + VOTE_WAIT_S
        need = len(self.voters()) // 2 + 1
        while time.time() < deadline and len(self._votes[epoch]) < need:
            await asyncio.sleep(0.1)
        votes = self._votes.pop(epoch, set())
        if len(votes) < need or epoch <= self.epoch:
            log.warning("election for epoch %d: %d of %d votes needed; not taking over", epoch, len(votes), need)
            return
        self.epoch, self.primary = epoch, self.index
        self.save_identity()
        await self._promote_local()
        self.broadcast({"t": "new_primary", "epoch": epoch, "primary": self.index})
        bus.publish("cluster", event="new_primary", epoch=epoch, primary=self.index)
        self._note(f"epoch {epoch}: took over as primary with {len(votes)} votes")

    async def _promote_local(self) -> None:
        ok = await asyncio.to_thread(self._pg_promote)
        if ok:
            self.stats["promotions"] += 1
            self.write_role("primary", None, None)
            await asyncio.to_thread(self._pg_fence, False)
            self.point_writes()
            log.warning("this node's database is now the primary (epoch %d)", self.epoch)

    # ================================================================ PostgreSQL control
    def _pg_exec(self, sql: str, autocommit: bool = False):
        if local_engine.dialect.name != "postgresql":
            return None
        with local_engine.connect() as c:
            if autocommit:
                c = c.execution_options(isolation_level="AUTOCOMMIT")
            r = c.execute(text(sql))
            try:
                return r.fetchall()
            except Exception:
                return None

    def _pg_status(self) -> dict:
        if local_engine.dialect.name != "postgresql":
            return {"ok": True, "recovery": self.primary != self.index, "lsn": "0/0", "error": ""}
        try:
            rows = self._pg_exec("SELECT pg_is_in_recovery(), "
                                 "CASE WHEN pg_is_in_recovery() THEN pg_last_wal_replay_lsn() "
                                 "ELSE pg_current_wal_lsn() END, current_setting('default_transaction_read_only')")
            rec, lsn, ro = rows[0]
            if rec is False:
                self.fenced = ro == "on"
            return {"ok": True, "recovery": bool(rec), "lsn": str(lsn) if lsn else None, "error": ""}
        except Exception as e:
            return {"ok": False, "recovery": None, "lsn": None, "error": str(e).splitlines()[0][:160]}

    def _pg_promote(self) -> bool:
        try:
            if local_engine.dialect.name == "postgresql":
                rows = self._pg_exec("SELECT pg_is_in_recovery()")
                if rows and rows[0][0]:
                    self._pg_exec("SELECT pg_promote(true, 60)", autocommit=True)
            return True
        except Exception as e:
            log.error("promoting the local database failed: %s", e)
            return False

    def _pg_fence(self, on: bool) -> None:
        if local_engine.dialect.name != "postgresql":
            self.fenced = on
            return
        try:
            self._pg_exec(f"ALTER SYSTEM SET default_transaction_read_only = {'on' if on else 'off'}", autocommit=True)
            self._pg_exec("SELECT pg_reload_conf()", autocommit=True)
            if on:   # end write sessions that started before the change
                self._pg_exec("SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                              "WHERE pid <> pg_backend_pid() AND backend_type = 'client backend'", autocommit=True)
            self.fenced = on
        except Exception as e:
            log.error("cannot %s the local database: %s", "fence" if on else "unfence", e)

    def conninfo(self, host: str, port: int) -> str:
        u = make_url(settings.database_url)
        return (f"host={host} port={port} user={u.username} password={u.password} "
                f"application_name=keyup_node{self.index}")

    def _pg_follow(self, host: str, port: int) -> None:
        if local_engine.dialect.name != "postgresql":
            return
        try:
            ci = self.conninfo(host, port).replace("'", "''")
            self._pg_exec(f"ALTER SYSTEM SET primary_conninfo = '{ci}'", autocommit=True)
            self._pg_exec("SELECT pg_reload_conf()", autocommit=True)
            log.info("local replica now follows %s:%d", host, port)
        except Exception as e:
            log.error("cannot point the local replica at %s:%d: %s", host, port, e)

    def write_role(self, role: str, host: str | None, port: int | None, action: str = "") -> None:
        """Tell the database supervisor (deploy/pg/keyup-pg.sh) what this node's database must be."""
        d = settings.pg_control_dir
        if not d:
            return
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, "role.env")
        seq = 0
        try:
            for line in open(path):
                if line.startswith("SEQ="):
                    seq = int(line[4:].strip() or 0)
        except OSError:
            pass
        u = make_url(settings.database_url)
        body = (f"ROLE={role}\nPRIMARY_HOST={host or ''}\nPRIMARY_PORT={port or ''}\nACTION={action}\n"
                f"SEQ={seq + 1 if action else seq}\nPGUSER_REPL={u.username}\nPGPASSWORD_REPL={u.password}\n")
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            f.write(body)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)

    def initial_role(self) -> None:
        """Before the local database starts: tell the supervisor whether it is the primary or a replica."""
        if not self.enabled or self.is_witness:
            return
        if self.primary == self.index:
            self.write_role("primary", None, None)
        else:
            p = self.peers.get(self.primary)
            if p:
                self.write_role("replica", p.mesh_host, int(p.info.get("pg_port") or 5432))

    # ================================================================ status
    def _note(self, text_: str) -> None:
        self.events.append({"ts": time.time(), "text": text_})
        del self.events[:-50]

    def status(self) -> dict:
        if not self.enabled:
            return {"enabled": False}
        me = {**self.my_info(), "up": True, "self": True, "rtt_ms": 0, "load": self.load(),
              "pg": self.pg, "fenced": self.fenced, "draining": self._draining()}
        nodes = [me]
        for p in sorted(self.peers.values(), key=lambda x: x.index):
            nodes.append({**p.info, "up": p.up, "self": False, "rtt_ms": p.rtt_ms, "load": p.hb.get("load", {}),
                          "pg": {"ok": p.hb.get("pg_ok"), "recovery": p.hb.get("recovery"), "lsn": p.hb.get("lsn")},
                          "fenced": p.hb.get("fenced"), "draining": p.hb.get("draining"),
                          "last_seen_s": round(time.time() - p.last_rx, 1) if p.last_rx else None})
        return {"enabled": True, "index": self.index, "name": settings.node_name, "role": self.role,
                "epoch": self.epoch, "primary": self.primary, "quorum": self.have_quorum(),
                "voters": sorted(self.voters()), "writable": self.primary_writable(), "fenced": self.fenced,
                "nodes": nodes, "events": self.events[-20:], "stats": self.stats}

    # ================================================================ clients
    def servers_for_clients(self) -> list[dict]:
        """Every node a client may use, this one first, then the least loaded."""
        out = [self._client_entry(self.my_info(), self.load(), True)]
        others = sorted((p for p in self.peers.values() if p.up and p.info.get("role", "full") == "full"
                         and not p.hb.get("draining")),
                        key=lambda p: (p.hb.get("load", {}).get("sites", 0) + p.hb.get("load", {}).get("legs", 0), p.index))
        for p in others:
            out.append(self._client_entry(p.info, p.hb.get("load", {}), False))
        return out

    @staticmethod
    def _client_entry(info: dict, load: dict, me: bool) -> dict:
        idx = int(info["index"])
        mesh = info.get("mesh_host") or hub_ip(idx)
        return {"index": idx, "name": info.get("name", ""), "control_url": f"http://{mesh}:{info.get('http_port', 8080)}",
                "voice_host": mesh, "voice_port": int(info.get("voice_port") or 50000),
                "public_url": info.get("public_url", ""), "wg_public_key": info.get("wg_public_key", ""),
                "wg_endpoint": info.get("wg_endpoint", ""), "hub_ip": hub_ip(idx),
                "load": (load or {}).get("sites", 0) + (load or {}).get("legs", 0), "this": me}

    def redirect_target(self, kind: str) -> dict | None:
        """Where a newly connecting client should go instead of here (load balancing), or None."""
        if not self.enabled:
            return None
        my = self.load()
        mine = my.get("sites", 0) if kind == "site" else my.get("legs", 0)
        best = None
        for p in self.up_peers():
            if p.info.get("role", "full") != "full" or p.hb.get("draining") or not p.hb.get("pg_ok"):
                continue
            theirs = p.hb.get("load", {}).get("sites" if kind == "site" else "legs", 0)
            if best is None or theirs < best[0]:
                best = (theirs, p)
        if best is None:
            return None
        if self._draining() or mine - best[0] >= 2:
            return self._client_entry(best[1].info, best[1].hb.get("load", {}), False)
        return None

    def set_draining(self, on: bool) -> None:
        self.ident["draining"] = bool(on)
        self.save_identity()


cluster = Cluster()
