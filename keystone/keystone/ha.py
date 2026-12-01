"""Active / standby election between the two controllers of a site.

Each controller polls the other directly (peer link between the routers). Channel units report to both,
every second, which controllers they can reach and which one says it is active: they are the witnesses
that keep a broken peer link from making both controllers active.

  * peer down (not seen directly, and no unit has seen it)      -> active
  * both up: the better one is active. Score = (uplink ok, priority):
      - a controller whose WAN is down hands the site to one whose WAN is up (after HANDOVER_S)
      - with preempt on, the higher priority takes the site back once it has been stable for PREEMPT_S
  * both claim active (peer link split): the lower priority yields at once
"""
from __future__ import annotations

import time

PEER_TIMEOUT_S = 3.0
HANDOVER_S = 5.0
PREEMPT_S = 30.0


class HaState:
    def __init__(self, name: str, priority: int, preempt: bool, preempt_after_s: float = PREEMPT_S):
        self.name, self.priority, self.preempt = name, priority, preempt
        self.preempt_after_s = preempt_after_s
        self.role = "standby"
        self.since = time.time()
        self.peer: dict = {}             # last state the peer reported directly
        self.peer_seen = 0.0
        self.witness: dict[str, dict] = {}   # unit -> {at, sees: {name: age}, roles: {name: role}}
        self.better_since: float | None = None
        self.changes = 0

    # ------------------------------------------------------------ inputs
    def peer_state(self, st: dict) -> None:
        self.peer, self.peer_seen = st, time.time()

    def witness_report(self, unit: str, sees: dict, roles: dict) -> None:
        self.witness[unit] = {"at": time.time(), "sees": sees or {}, "roles": roles or {}}

    # ------------------------------------------------------------ views
    def peer_direct(self) -> bool:
        return time.time() - self.peer_seen < PEER_TIMEOUT_S

    def peer_name(self) -> str | None:
        if self.peer.get("name"):
            return self.peer["name"]
        for w in self.witness.values():
            for n in w["sees"]:
                if n != self.name:
                    return n
        return None

    def peer_via_units(self) -> tuple[bool, str | None]:
        """(a channel unit sees the peer, the role it says it has)."""
        pn, t = self.peer_name(), time.time()
        if pn is None:
            return False, None
        seen, role = False, None
        for w in self.witness.values():
            if t - w["at"] < PEER_TIMEOUT_S and float(w["sees"].get(pn, 1e9)) < PEER_TIMEOUT_S:
                seen = True
                role = w["roles"].get(pn) or role
        return seen, role

    # ------------------------------------------------------------ decision
    def decide(self, uplink_ok: bool) -> str:
        t = time.time()
        me = (1 if uplink_ok else 0, self.priority)
        direct = self.peer_direct()
        via_units, unit_role = self.peer_via_units()
        if not direct and not via_units:
            return self._set("active", "peer down")
        if direct:
            peer_role = self.peer.get("role")
            peer = (1 if self.peer.get("uplink_ok") else 0, int(self.peer.get("priority", 0)))
        else:
            peer_role, peer = unit_role, None
        if self.role == "active":
            if peer_role == "active":       # split: the lower priority yields
                peer_prio = int(self.peer.get("priority", 0)) if direct else None
                if peer_prio is not None and peer_prio > self.priority:
                    return self._set("standby", "both active; peer has priority")
                if peer_prio is None and self.priority < 100:
                    return self._set("standby", "both active (seen by units); yielding")
                return self.role
            if peer is not None and peer > me:
                need = HANDOVER_S if peer[0] > me[0] else (self.preempt_after_s if self.preempt else None)
                if need is not None:
                    self.better_since = self.better_since or t
                    if t - self.better_since >= need:
                        return self._set("standby", "peer is better" if peer[0] > me[0] else "preempted by peer")
                    return self.role
            self.better_since = None
            return self.role
        # standby
        self.better_since = None
        if peer_role == "active":
            return self.role
        if peer is not None and me > peer:
            return self._set("active", "better than peer")
        if peer is not None and me == peer:
            return self.role
        if peer is None and peer_role is None and self.priority >= 100:
            return self._set("active", "no active controller seen")
        return self.role

    def _set(self, role: str, why: str) -> str:
        if role != self.role:
            self.role, self.since, self.changes = role, time.time(), self.changes + 1
            self.last_reason = why
        return self.role

    def status(self) -> dict:
        via, role = self.peer_via_units()
        return {"name": self.name, "role": self.role, "since": self.since, "priority": self.priority,
                "peer": {"name": self.peer_name(), "direct": self.peer_direct(), "via_units": via,
                         "role": self.peer.get("role") if self.peer_direct() else role,
                         "uplink_ok": self.peer.get("uplink_ok")},
                "units_reporting": len([w for w in self.witness.values() if time.time() - w["at"] < PEER_TIMEOUT_S]),
                "changes": self.changes, "reason": getattr(self, "last_reason", "")}
