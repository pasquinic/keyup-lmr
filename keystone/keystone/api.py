"""Keystone local API on the site LAN(s): channel units, the peer controller, status."""
from __future__ import annotations

import asyncio
import json
import secrets

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect

from lmrcommon.protocol import Msg


def make_app(ks) -> FastAPI:
    app = FastAPI(title="Keystone site controller", docs_url=None, redoc_url=None)

    @app.get("/ha/state")
    def ha_state():
        return ks.ha_info()

    @app.post("/ha/witness")
    async def ha_witness(request: Request):
        """A channel unit reports which controllers it can reach (it is the tie-breaker of the pair)."""
        body = await request.json()
        if not secrets.compare_digest(str(body.get("secret", "")), ks.cfg["lan_secret"]):
            raise HTTPException(403)
        ks.ha.witness_report(str(body.get("unit", ""))[:64], body.get("sees") or {}, body.get("roles") or {})
        return {"name": ks.name, "role": ks.ha.role, "voice_port": int(ks.cfg["lan"]["voice_port"])}

    @app.post("/ha/sync")
    async def ha_sync(request: Request):
        if not ks.accept_sync(await request.json()):
            raise HTTPException(409)
        return {"ok": True}

    @app.get("/status")
    def status():
        return ks.status()

    @app.get("/healthz")
    def healthz():
        return {"ok": True, "role": ks.ha.role, "mode": ks.mode}

    @app.post("/test/peer_link")
    async def test_peer_link(request: Request):
        """Lab only (KEYSTONE_TEST=1): cut / restore the direct link to the peer controller."""
        import os
        if os.getenv("KEYSTONE_TEST") != "1":
            raise HTTPException(404)
        body = await request.json()
        if body.get("up", True):
            ks.cfg["peer_urls"] = ks.cfg.get("_peer_urls", ks.cfg["peer_urls"])
        else:
            ks.cfg["_peer_urls"], ks.cfg["peer_urls"] = ks.cfg["peer_urls"], []
        return {"ok": True}

    @app.websocket("/edge/ws")
    async def unit_ws(ws: WebSocket):
        await ws.accept()
        try:
            hello = json.loads(await asyncio.wait_for(ws.receive_text(), 10))
        except Exception:
            await ws.close(code=4000)
            return
        if hello.get("type") != Msg.HELLO:
            await ws.close(code=4000)
            return
        u = await ks.unit_hello(ws, hello)
        if u is None:
            await ws.close(code=4003)
            return
        try:
            while True:
                await ks.unit_message(u, json.loads(await ws.receive_text()))
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            await ks.unit_gone(u)

    return app
