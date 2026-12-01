"""Process-wide singletons, initialised in main.lifespan()."""
from __future__ import annotations


class AppState:
    ctl = None         # CallController
    wg = None          # WireGuardManager
    transcoder = None  # TranscoderService
    sip = None         # SipGateway | None
    poc = None         # PocGateway
    dispatch = None    # DispatchGateway
    recorder = None    # Recorder
    cluster = None     # Cluster (services/cluster.py)
    started = 0.0


state = AppState()
