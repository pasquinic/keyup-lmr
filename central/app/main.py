"""KeyUp (LMR Trunking System) -- central management & call processing server."""
from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import tarfile
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles

from lmrcommon.protocol import Msg
from lmrcommon.vocoder import VocoderPool

from .api import router
from .config import settings
from .db import Base, engine, import_legacy_tables, read_scope, relax_orphan_columns, session_scope, upgrade_schema
from .models import DispatchConsole, EdgeDevice, Site, SystemSetting, User, DEFAULT_SYSTEM_SETTINGS
from .security import hash_secret, user_for_token, verify_secret
from .services.call_controller import CallController, EdgeSession, VoiceProtocol
from .services.cluster import cluster, hub_ip
from .services.events import bus
from .services.transcoder import TranscoderService
from .services.wireguard import WireGuardManager
from .state import state

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
log = logging.getLogger("central")
HERE = os.path.dirname(__file__)
EDGE_SRC = os.getenv("EDGE_SRC_DIR", os.path.abspath(os.path.join(HERE, "..", "..")))


def seed(clustered: bool = False) -> None:
    Base.metadata.create_all(engine)
    upgrade_schema(log)
    relax_orphan_columns(log)
    import_legacy_tables(log)
    with session_scope() as db:
        if not db.query(User).count():
            db.add(User(username=settings.admin_user, password_hash=hash_secret(settings.admin_password)))
            log.warning("created admin user '%s' -- change the password", settings.admin_user)
        for k, v in DEFAULT_SYSTEM_SETTINGS.items():
            if not db.get(SystemSetting, k):
                db.add(SystemSetting(key=k, value=v))
        if not clustered:     # in a cluster, sites may be connected to the other servers
            for s in db.query(Site).all():
                s.status = "offline"
            for d in db.query(EdgeDevice).all():
                d.connected = False


async def wait_for_local_db() -> None:
    """A joining server's replica is being copied from the primary; wait until it accepts reads."""
    from sqlalchemy import text
    t0 = time.time()
    while True:
        try:
            with engine.connect() as c:
                c.execute(text("SELECT 1"))
            return
        except Exception as e:
            if time.time() - t0 > 5:
                log.info("waiting for the local database (%s)", str(e).splitlines()[0][:120])
            await asyncio.sleep(2)


def local_db_is_primary() -> bool:
    from sqlalchemy import text
    if engine.dialect.name != "postgresql":
        return True
    with engine.connect() as c:
        return not c.execute(text("SELECT pg_is_in_recovery()")).scalar()


@asynccontextmanager
async def lifespan(app: FastAPI):
    state.started = time.time()
    state.cluster = cluster
    await cluster.start()                       # join / resume before touching the database
    server_ip = hub_ip(cluster.index) if cluster.enabled else None
    state.wg = WireGuardManager(settings.wg_interface, settings.wg_subnet, settings.wg_port,
                                settings.node_wg_endpoint or settings.wg_endpoint, settings.data_dir,
                                settings.wg_enabled, server_ip=server_ip)
    cluster.wg = state.wg
    if cluster.enabled:
        state.wg.cluster_peers = lambda: [s for s in cluster.servers_for_clients() if not s["this"]]
    if cluster.enabled and cluster.is_witness:
        async for _ in _witness(app):
            yield
        return
    if cluster.enabled:
        cluster.initial_role()
        await wait_for_local_db()
        p = cluster.peers.get(cluster.primary)
        if p is not None and not local_db_is_primary():
            await asyncio.to_thread(cluster._pg_follow, p.mesh_host, int(p.info.get("pg_port") or 5432))
    if not cluster.enabled or (cluster.primary == cluster.index and local_db_is_primary()):
        seed(cluster.enabled)
    with read_scope() as db:
        peers = [(d.wg_public_key, d.wg_ip) for d in db.query(EdgeDevice).filter(EdgeDevice.status == "active")]
        peers += [(c.wg_public_key, c.wg_ip) for c in db.query(DispatchConsole) if c.wg_public_key and c.wg_ip]
    try:
        state.wg.ensure_up(peers)
    except Exception as e:
        log.error("WireGuard setup failed: %s", e)
    for p in cluster.peers.values():           # the mesh to the other servers
        if p.info.get("wg_public_key"):
            try:
                state.wg.add_node_peer(p.info["wg_public_key"], p.mesh_host, p.info.get("wg_endpoint", ""))
            except Exception as e:
                log.warning("WireGuard peer for node %d: %s", p.index, e)
    pool = VocoderPool(settings.dvsi_ports, settings.dvsi_baud)
    state.transcoder = TranscoderService(pool)
    state.ctl = CallController(state.transcoder)
    if cluster.enabled:
        state.ctl.cluster, state.ctl.node_index = cluster, cluster.index
        cluster.ctl = state.ctl
        for p in cluster.peers.values():
            state.ctl.add_peer_node(p)
    state.ctl.refresh_names()
    loop = asyncio.get_running_loop()
    transport, _ = await loop.create_datagram_endpoint(lambda: VoiceProtocol(state.ctl),
                                                       local_addr=(settings.voice_bind, settings.voice_port))
    from .services.recorder import Recorder
    from .services.shipping import Shipper
    state.recorder = Recorder(state.ctl)
    state.recorder.cluster = cluster if cluster.enabled else None
    state.ctl.recorder = state.recorder
    state.ctl.refresh_names()
    state.recorder.shipper = Shipper(state.recorder)
    tasks = [asyncio.create_task(state.ctl.watchdog()), asyncio.create_task(state.recorder.housekeeping()),
             asyncio.create_task(state.recorder.shipper.run())]
    from .services.poc import PocGateway
    from .services.dispatch import DispatchGateway
    state.poc = PocGateway(state.ctl)
    state.dispatch = DispatchGateway(state.ctl, state.poc)
    tasks += [asyncio.create_task(state.poc.run()), asyncio.create_task(state.dispatch.run())]
    if cluster.enabled:
        from .api import changed
        cluster.on_changed = changed
        tasks.append(asyncio.create_task(cluster.run()))
    if settings.ari_enabled:
        from .services.sip_gateway import SipGateway
        state.sip = SipGateway(state.ctl)
        state.ctl.sip_gateway = state.sip
        tasks.append(asyncio.create_task(state.sip.run()))
    log.info("central up: http :%d, voice udp :%d, wg %s (%s), %d DVSI vocoders",
             settings.http_port, settings.voice_port, state.wg.server_ip,
             "kernel" if state.wg.enabled else "mock", pool.hardware_count)
    yield
    for t in tasks:
        t.cancel()
    transport.close()
    from .db import writer
    writer.flush(5)


async def _witness(app):
    """A witness server: it only votes in database elections (two-site clusters)."""
    try:
        state.wg.ensure_up([])
    except Exception as e:
        log.error("WireGuard setup failed: %s", e)
    for p in cluster.peers.values():
        if p.info.get("wg_public_key"):
            try:
                state.wg.add_node_peer(p.info["wg_public_key"], p.mesh_host, p.info.get("wg_endpoint", ""))
            except Exception as e:
                log.warning("WireGuard peer for node %d: %s", p.index, e)
    task = asyncio.create_task(cluster.run())
    log.info("witness node %d up (votes only)", cluster.index)
    yield
    task.cancel()


app = FastAPI(title="KeyUp — LMR Trunking Central", version="0.1.0", lifespan=lifespan)
app.include_router(router)
app.mount("/static", StaticFiles(directory=os.path.join(HERE, "static")), name="static")


@app.get("/", include_in_schema=False)
def index():
    return FileResponse(os.path.join(HERE, "static", "index.html"))


@app.get("/healthz", include_in_schema=False)
def healthz():
    out = {"ok": True, "sites": len(state.ctl.sessions) if state.ctl else 0}
    if cluster.enabled:
        out.update(node=cluster.index, epoch=cluster.epoch, primary=cluster.primary, quorum=cluster.have_quorum())
    return out


# ------------------------------------------------------------ edge bootstrap downloads
@app.get("/edge/install.sh", include_in_schema=False)
def edge_install():
    return PlainTextResponse(open(os.path.join(EDGE_SRC, "edge", "install.sh")).read())


_agent_tgz: bytes | None = None


@app.get("/edge/agent.tar.gz", include_in_schema=False)
def edge_agent():
    global _agent_tgz
    if _agent_tgz is None:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for sub in ("lmrcommon", "edge"):
                tar.add(os.path.join(EDGE_SRC, sub), arcname=sub,
                        filter=lambda ti: None if "__pycache__" in ti.name else ti)
        _agent_tgz = buf.getvalue()
    return Response(_agent_tgz, media_type="application/gzip")


# ------------------------------------------------------------ edge control channel
@app.websocket("/edge/ws")
async def edge_ws(ws: WebSocket):
    await ws.accept()
    remote_ip = ws.client.host if ws.client else ""
    try:
        hello = json.loads(await asyncio.wait_for(ws.receive_text(), 10))
    except Exception:
        await ws.close(code=4000)
        return
    if hello.get("type") != Msg.HELLO:
        await ws.close(code=4000)
        return
    with read_scope() as db:
        dev = db.get(EdgeDevice, int(hello.get("device_id", 0)))
        ok = dev and dev.status == "active" and verify_secret(hello.get("device_secret", ""), dev.secret_hash)
        if ok and not settings.allow_untunneled_edges and remote_ip != dev.wg_ip:
            log.warning("edge %s connected from %s, expected tunnel ip %s", dev.id, remote_ip, dev.wg_ip)
            ok = False
        site = dev.site if ok else None
        if ok:
            db.expunge(dev)
            db.expunge(site)
    if not ok:
        await ws.send_text(json.dumps({"type": "error", "error": "authentication failed"}))
        await ws.close(code=4003)
        return
    if cluster.enabled and not hello.get("redirected"):
        target = cluster.redirect_target("site")      # load balancing / draining
        if target is not None:
            await ws.send_text(json.dumps({"type": "redirect", "server": target,
                                           "servers": cluster.servers_for_clients()}))
            await ws.close(code=4010)
            log.info("site %s sent to node %d (%s)", site.id, target["index"], target["name"])
            return
    sess = EdgeSession(state.ctl, ws, dev, site, hello, remote_ip)
    await state.ctl.register_edge(sess)
    try:
        while True:
            msg = json.loads(await ws.receive_text())
            await state.ctl.handle_edge_message(sess, msg)
    except (WebSocketDisconnect, RuntimeError):
        pass
    except Exception:
        log.exception("edge ws error")
    finally:
        await state.ctl.unregister_edge(sess)


# ------------------------------------------------------------ cluster mesh
@app.websocket("/cluster/ws")
async def cluster_ws(ws: WebSocket):
    await cluster.accept(ws)


def _check_node_mac(request: Request, *parts) -> None:
    from .services.cluster import sign
    import hmac as _hmac
    try:
        node, ts = int(request.headers.get("X-KeyUp-Node", "0")), int(request.headers.get("X-KeyUp-Ts", "0"))
    except ValueError:
        raise HTTPException(403)
    want = sign(cluster.secret, parts[0], node, ts, *parts[1:])
    if not cluster.enabled or abs(time.time() - ts) > 300 or \
            not _hmac.compare_digest(request.headers.get("X-KeyUp-Mac", ""), want):
        raise HTTPException(403)


@app.put("/cluster/recording", include_in_schema=False)
async def cluster_recording_put(request: Request, path: str):
    """A recording copied from the server that owns the call."""
    from .services.recorder import Recorder
    data = await request.body()
    _check_node_mac(request, "rec", path, len(data))
    if not await asyncio.to_thread(Recorder.store_copy, path, data):
        raise HTTPException(400, "bad path")
    return {"ok": True}


@app.get("/cluster/recording", include_in_schema=False)
async def cluster_recording_get(request: Request, path: str):
    from .services.recorder import recordings_dir
    _check_node_mac(request, "get", path)
    root = os.path.realpath(recordings_dir())
    p = os.path.realpath(os.path.join(root, path))
    if not p.startswith(root + os.sep) or not os.path.isfile(p):
        raise HTTPException(404)
    return FileResponse(p)


# ------------------------------------------------------------ dashboard live feed
@app.websocket("/poc/ws")
async def poc_ws(ws: WebSocket):
    """KeyUp PoC phone app (see services/poc.py and docs/poc-protocol.md)."""
    await state.poc.handle(ws)


@app.websocket("/console/ws")
async def console_ws(ws: WebSocket):
    """KeyUp Dispatch Console (see services/dispatch.py)."""
    await state.dispatch.handle(ws)


@app.websocket("/ws/dashboard")
async def dashboard_ws(ws: WebSocket):
    with session_scope() as db:
        user = user_for_token(db, ws.query_params.get("token", ""))
    if not user:
        await ws.close(code=4001)
        return
    await ws.accept()
    q = bus.subscribe()
    try:
        await ws.send_text(json.dumps({"event": "snapshot", "call_processing": state.ctl.status()}))
        while True:
            try:
                evt = await asyncio.wait_for(q.get(), 5)
            except asyncio.TimeoutError:
                evt = {"event": "tick", "call_processing": state.ctl.status()}
            await ws.send_text(json.dumps(evt, default=str))
    except Exception:
        pass
    finally:
        bus.unsubscribe(q)


def run():
    import uvicorn
    uvicorn.run("app.main:app", host=settings.http_host, port=settings.http_port, proxy_headers=True)


if __name__ == "__main__":
    run()
