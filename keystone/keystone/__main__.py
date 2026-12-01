"""keystone entry point:  python -m keystone -c /etc/keystone/keystone.yaml

  --routeros-wg   print RouterOS commands for this controller's WireGuard tunnel (MikroTik routers run
                  the tunnel in RouterOS itself; set wireguard.enabled: false in keystone.yaml)
"""
from __future__ import annotations

import argparse
import asyncio
import logging

import uvicorn

from lmr_edge.enroll import enroll, write_wireguard
from lmr_edge.state import State

from . import config as cfgmod
from .api import make_app
from .controller import Keystone

log = logging.getLogger("keystone")


class _Udp(asyncio.DatagramProtocol):
    def __init__(self, handler):
        self.handler = handler

    def datagram_received(self, data, addr):
        try:
            self.handler(data, addr[:2])
        except Exception:
            log.exception("voice datagram")


async def run(cfg: dict, state: State) -> None:
    ks = Keystone(cfg, state)
    loop = asyncio.get_running_loop()
    lan = cfg["lan"]
    ks.transport_lan, _ = await loop.create_datagram_endpoint(lambda: _Udp(ks.on_lan_datagram),
                                                              local_addr=(lan["host"], int(lan["voice_port"])))
    ks.transport_wan, _ = await loop.create_datagram_endpoint(lambda: _Udp(ks.on_wan_datagram),
                                                              local_addr=("0.0.0.0", 0))
    ks._dscp(ks.transport_lan, int(cfg["sbc"]["dscp_voice"]))
    ks._dscp(ks.transport_wan, int(cfg["sbc"]["dscp_voice"]))
    server = uvicorn.Server(uvicorn.Config(make_app(ks), host=lan["host"], port=int(lan["port"]),
                                           log_level="warning", lifespan="off"))
    log.info("keystone %s (priority %d) on %s:%s, voice %s", ks.name, ks.ha.priority, lan["host"], lan["port"],
             lan["voice_port"])
    await asyncio.gather(server.serve(), ks.ha_loop(), ks.probe_loop(), ks.watchdog())


def routeros_script(cfg: dict, state: State) -> str:
    w = state.get("wireguard") or {}
    peers = w.get("peers") or [{"public_key": w.get("server_public_key"), "endpoint": w.get("endpoint"),
                                "allowed_ips": w.get("allowed_ips")}]
    iface = cfg["wireguard"].get("interface", "ks0")
    lines = [f"# KeyUp tunnel for Keystone {cfg['name']} (paste into the RouterOS terminal)",
             f"/interface wireguard add name={iface} private-key=\"{state.get('wg_private_key')}\" mtu=1420",
             f"/ip address add address={w.get('address')} interface={iface}"]
    for p in peers:
        host, _, port = (p.get("endpoint") or "").rpartition(":")
        lines.append(f"/interface wireguard peers add interface={iface} public-key=\"{p['public_key']}\" "
                     f"endpoint-address={host} endpoint-port={port} allowed-address={p['allowed_ips']} "
                     "persistent-keepalive=15s")
        lines.append(f"/ip route add dst-address={p['allowed_ips']} gateway={iface}")
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser(prog="keystone")
    ap.add_argument("-c", "--config", default="/etc/keystone/keystone.yaml")
    ap.add_argument("--routeros-wg", action="store_true", help="print the RouterOS WireGuard commands and exit")
    args = ap.parse_args()
    cfg = cfgmod.load(args.config)
    logging.basicConfig(level=cfg.get("log_level", "INFO"), format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    import os
    os.makedirs(cfg["state_dir"], exist_ok=True)
    state = State(cfg["state_dir"])
    enroll(cfg, state)                       # this controller is one of the site's edge devices
    if args.routeros_wg:
        print(routeros_script(cfg, state))
        return
    write_wireguard(cfg, state)
    asyncio.run(run(cfg, state))


if __name__ == "__main__":
    main()
