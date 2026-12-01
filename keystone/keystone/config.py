"""Keystone configuration (/etc/keystone/keystone.yaml)."""
from __future__ import annotations

import copy
import os

import yaml

DEFAULTS = {
    "name": "A",                        # this controller of the pair (A / B)
    "priority": 100,                    # higher wins when both are healthy (A 100, B 50)
    "preempt": True,                    # the higher-priority controller takes the site back when it returns
    "preempt_after_s": 30,              # ... once it has been healthy this long
    "peer_urls": [],                    # the other controller's local API, e.g. [http://10.255.0.2:8091]
    # --- northbound: this controller is the site's edge device on the KeyUp servers
    "server_url": "https://lmr.example.com",
    "enrollment_token": "",
    "control_url": "",                  # lab override; normally learned at enrollment (tunnel address)
    "state_dir": "/var/lib/keystone",
    "wireguard": {"enabled": True, "interface": "ks0", "config_dir": "/etc/wireguard"},
    # --- southbound: the site LAN(s) to the channel units
    "lan": {"host": "0.0.0.0", "port": 8091, "voice_port": 50010},
    "lan_secret": "",                   # shared by both controllers and every channel unit
    # --- border control
    "sbc": {
        "max_network_calls": 0,         # concurrent calls over the WAN (0 = no limit)
        "dscp_voice": 46,               # EF for voice, CS3 for signalling (0 = off)
        "dscp_signalling": 24,
        "max_frames_per_s": 60,         # per channel unit, per call (50 = one voice stream)
    },
    # --- site trunking (WAN / KeyUp servers unreachable)
    "site_trunking": {"timeout_s": 6},
    "log_level": "INFO",
}


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def load(path: str) -> dict:
    data = {}
    if os.path.exists(path):
        with open(path) as f:
            data = yaml.safe_load(f) or {}
    cfg = _merge(DEFAULTS, data)
    if not cfg["lan_secret"]:
        raise SystemExit("keystone: lan_secret must be set (the same on both controllers and every channel unit)")
    return cfg
