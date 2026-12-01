#!/usr/bin/env python3
"""Keystone lab: a site with a redundant pair of site controllers and two dual-homed channel units, plus an
ordinary edge site, against one KeyUp server (no radios, no WireGuard).

  python3 tests/lab_keystone_e2e.py

Checks:
  * controller A (priority) is active, B standby; both units connect to A; the site is online through A
  * wide area: a call from unit 1 is heard at the other site and on unit 2's channel of the same
    talkgroup (through the KeyUp server and back down through the controller), not on other talkgroups
  * border control: a unit with the wrong site secret is refused; the WAN call cap denies a second call
  * controller A dies: B takes over in seconds, the units move to B, the site is back online, calls work
  * A returns: it takes the site back after the preempt hold time
  * the direct link between the controllers breaks: the units still see both, nothing changes
  * WAN lost: the active controller runs the site (site trunking) -- unit 1 is heard on unit 2, radios get
    SITE TRUNKING; WAN back: wide area again and the call log reaches the server
  * both controllers gone: the units fall back to their own site trunking
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
PORT = 18120
BASE = f"http://127.0.0.1:{PORT}"
KS = {"A": (18131, 50131, 100), "B": (18132, 50132, 50)}
PI = {"pi1": 18141, "pi2": 18142}
EDGE2 = 18143
SECRET = "lab-site-secret"
TOKEN = ""


def req(method, path, body=None, base=BASE, auth=True, timeout=10):
    r = urllib.request.Request(base + path, method=method, data=json.dumps(body).encode() if body is not None else None)
    r.add_header("content-type", "application/json")
    if auth and TOKEN:
        r.add_header("authorization", f"Bearer {TOKEN}")
    with urllib.request.urlopen(r, timeout=timeout) as resp:
        return json.loads(resp.read() or b"{}")


def wait(pred, timeout=30, msg=""):
    t, last = time.time(), None
    while time.time() - t < timeout:
        try:
            if pred():
                return
        except Exception as e:
            last = e
        time.sleep(0.3)
    raise AssertionError(f"timeout waiting for {msg} ({last})")


def ks(name, path="/status"):
    return req("GET", path, base=f"http://127.0.0.1:{KS[name][0]}", auth=False, timeout=3)


def pi(name, path="/status", method="GET"):
    return req(method, path, {} if method == "POST" else None, base=f"http://127.0.0.1:{PI[name]}", auth=False)


def chan(base_port, name):
    st = req("GET", "/status", base=f"http://127.0.0.1:{base_port}", auth=False)
    return next(c for c in st["channels"] if c["name"] == name)


def key(port, chan_id, seconds, unit):
    req("POST", f"/sim/key?channel={chan_id}&seconds={seconds}&unit={unit}", {}, base=f"http://127.0.0.1:{port}", auth=False)


def main():
    global TOKEN
    tmp = tempfile.mkdtemp(prefix="keyup-keystone-")
    env = {**os.environ, "PYTHONPATH": f"{ROOT}:{ROOT}/central", "LMR_DATA_DIR": tmp,
           "DATABASE_URL": f"sqlite:///{tmp}/lmr.db", "WG_ENABLED": "false", "ALLOW_UNTUNNELED_EDGES": "true",
           "HTTP_PORT": str(PORT), "VOICE_PORT": "15020", "HTTP_HOST": "127.0.0.1", "LOG_LEVEL": "WARNING"}
    procs: dict[str, subprocess.Popen] = {}
    ok = False

    def start_central():
        procs["central"] = subprocess.Popen([sys.executable, "-m", "app.main"], cwd=f"{ROOT}/central", env=env,
                                            stdout=open(f"{tmp}/central.log", "a"), stderr=subprocess.STDOUT)
        wait(lambda: req("GET", "/healthz", auth=False)["ok"], msg="central")

    def start_ks(name, token):
        port, vport, prio = KS[name]
        peer = [f"http://127.0.0.1:{KS[n][0]}" for n in KS if n != name]
        d = f"{tmp}/ks{name}"
        os.makedirs(d, exist_ok=True)
        if not os.path.exists(f"{d}/keystone.yaml"):
            with open(f"{d}/keystone.yaml", "w") as f:
                f.write(f"name: {name}\npriority: {prio}\npreempt_after_s: 5\npeer_urls: {json.dumps(peer)}\n"
                        f"server_url: {BASE}\ncontrol_url: {BASE}\nenrollment_token: {token}\nstate_dir: {d}/state\n"
                        f"wireguard: {{enabled: false}}\nlan: {{host: 127.0.0.1, port: {port}, voice_port: {vport}}}\n"
                        f"lan_secret: {SECRET}\nsbc: {{max_network_calls: 1}}\nsite_trunking: {{timeout_s: 4}}\n"
                        "log_level: INFO\n")
        procs[f"ks{name}"] = subprocess.Popen([sys.executable, "-m", "keystone", "-c", f"{d}/keystone.yaml"],
                                              cwd=tmp, env={**env, "PYTHONPATH": f"{ROOT}:{ROOT}/edge:{ROOT}/keystone",
                                                            "KEYSTONE_TEST": "1"},
                                              stdout=open(f"{tmp}/ks{name}.log", "a"), stderr=subprocess.STDOUT)
        wait(lambda: ks(name, "/healthz")["ok"], msg=f"keystone {name}")

    def start_edge(name, port, extra):
        d = f"{tmp}/{name}"
        os.makedirs(d, exist_ok=True)
        with open(f"{d}/config.yaml", "w") as f:
            f.write(f"state_dir: {d}/state\nradio_backend: sim\nwireguard: {{enabled: false}}\n"
                    f"local_api: {{port: {port}}}\nlog_level: INFO\n"
                    f"notifications: {{data: {{targets: [talkgroups]}}}}\n" + extra)
        procs[name] = subprocess.Popen([sys.executable, "-m", "lmr_edge", "-c", f"{d}/config.yaml"], cwd=f"{ROOT}/edge",
                                       env={**env, "PYTHONPATH": f"{ROOT}:{ROOT}/edge"},
                                       stdout=open(f"{tmp}/{name}.log", "a"), stderr=subprocess.STDOUT)

    def stop(name, kill=False):
        p = procs.pop(name, None)
        if p:
            (p.kill if kill else p.terminate)()
            p.wait()

    try:
        start_central()
        TOKEN = req("POST", "/api/auth/login", {"username": "admin", "password": "admin"}, auth=False)["token"]
        req("POST", "/api/sites", {"id": 1, "name": "Hill", "keystone_pair": True})
        req("POST", "/api/sites", {"id": 2, "name": "Town"})
        req("POST", "/api/talkgroups", {"id": 100, "name": "Fire", "hang_time_ms": 1500})
        req("POST", "/api/talkgroups", {"id": 200, "name": "PW"})
        for site, slot, name, tg, unit in [(1, 1, "H-1", 100, "pi1"), (1, 2, "H-2", 100, "pi2"),
                                           (1, 3, "H-3", 200, "pi2"), (2, 1, "T-1", 100, "")]:
            req("POST", "/api/channels", {"site_id": site, "slot": slot, "name": name, "mode": "ANALOG",
                                          "talkgroup_id": tg, "unit": unit})
        req("POST", "/api/subscribers", {"id": 1001, "alias": "E1", "talkgroup_ids": [100, 200]})
        req("POST", "/api/subscribers", {"id": 1002, "alias": "E2", "talkgroup_ids": [100, 200]})
        for name in ("A", "B"):
            start_ks(name, req("POST", "/api/enrollment/tokens", {"site_id": 1, "auto_approve": True})["token"])
        for name, port in PI.items():
            urls = [f"http://127.0.0.1:{KS[n][0]}" for n in ("A", "B")]
            start_edge(name, port, f"keystone: {{urls: {json.dumps(urls)}, unit: {name}, secret: {SECRET}}}\n"
                                   "site_trunking: {timeout_s: 8}\n")
        tok = req("POST", "/api/enrollment/tokens", {"site_id": 2, "auto_approve": True})["token"]
        start_edge("edge2", EDGE2, f"server_url: {BASE}\ncontrol_url: {BASE}\nenrollment_token: {tok}\n")

        wait(lambda: ks("A")["ha"]["role"] == "active" and ks("B")["ha"]["role"] == "standby", 20, "A active, B standby")
        wait(lambda: sorted(ks("A")["units"]) == ["pi1", "pi2"], 30, "units on A")
        wait(lambda: req("GET", "/healthz", auth=False)["sites"] == 2, 30, "both sites online")
        wait(lambda: [c["name"] for c in pi("pi2")["channels"]] == ["H-2", "H-3"], 20, "pi2 has only its channels")
        devs = [d for d in req("GET", "/api/devices") if d["site_id"] == 1]
        assert sum(d["status"] == "active" for d in devs) == 2, devs
        print("ok  controller A active, B standby; both units on A (each with only its own channels); "
              "both controllers enrolled for the site")

        ids = {n: chan(PI[p], n)["id"] for p, n in [("pi1", "H-1"), ("pi2", "H-2"), ("pi2", "H-3")]}
        t1 = chan(EDGE2, "T-1")["id"]

        def played():
            return {"H-2": chan(PI["pi2"], "H-2")["voice_frames_played"], "H-3": chan(PI["pi2"], "H-3")["voice_frames_played"],
                    "T-1": chan(EDGE2, "T-1")["voice_frames_played"], "H-1": chan(PI["pi1"], "H-1")["voice_frames_played"]}

        b = played()
        key(PI["pi1"], ids["H-1"], 1.5, 1001)
        try:
            wait(lambda: played()["T-1"] - b["T-1"] >= 70 and played()["H-2"] - b["H-2"] >= 70, 20, "wide-area call heard")
        except AssertionError:
            print("DEBUG", played(), b, json.dumps(ks("A"))[:1500], json.dumps(chan(PI["pi1"], "H-1")))
            raise
        assert played()["H-3"] == b["H-3"], "other talkgroup must stay quiet"
        wait(lambda: not req("GET", "/api/dashboard")["call_processing"]["active_calls"], 20, "call end")
        print("ok  wide area through the controller: unit 1 heard at the other site and on unit 2's TG 100 channel, "
              "not on TG 200")

        # border control
        try:
            req("POST", "/ha/witness", {"unit": "x", "secret": "wrong"}, base=f"http://127.0.0.1:{KS['A'][0]}", auth=False)
            raise AssertionError("bad secret accepted")
        except urllib.error.HTTPError as e:
            assert e.code == 403
        key(PI["pi1"], ids["H-1"], 2.0, 1001)
        time.sleep(0.5)
        key(PI["pi2"], ids["H-3"], 0.8, 1002)          # second WAN call while one is running: cap is 1
        wait(lambda: ks("A")["stats"]["denied_capacity"] >= 1, 10, "capacity denial")
        wait(lambda: not req("GET", "/api/dashboard")["call_processing"]["active_calls"], 20, "call end")
        print("ok  border control: wrong site secret refused, second WAN call denied by the call cap")

        # controller A dies
        time.sleep(2.5)
        stop("ksA", kill=True)
        t0 = time.time()
        wait(lambda: ks("B")["ha"]["role"] == "active", 15, "B takes over")
        wait(lambda: sorted(ks("B")["units"]) == ["pi1", "pi2"], 20, "units on B")
        wait(lambda: req("GET", "/api/sites")[0]["status"] == "online" and ks("B")["north_connected"], 20, "site via B")
        took = time.time() - t0
        b = played()
        key(PI["pi1"], ids["H-1"], 1.0, 1001)
        wait(lambda: played()["T-1"] - b["T-1"] >= 45, 20, "call through B")
        print(f"ok  controller A died: B active and carrying the site in {took:.1f} s, call heard through B")

        # A returns and takes the site back after the preempt hold time
        wait(lambda: not req("GET", "/api/dashboard")["call_processing"]["active_calls"], 20, "call end")
        start_ks("A", "")
        wait(lambda: ks("A")["ha"]["role"] == "active" and ks("B")["ha"]["role"] == "standby", 30, "A back")
        wait(lambda: sorted(ks("A")["units"]) == ["pi1", "pi2"], 20, "units back on A")
        print("ok  controller A returned and took the site back after the preempt hold time")

        # the link between the controllers breaks; the units still see both
        for n in ("A", "B"):
            req("POST", "/test/peer_link", {"up": False}, base=f"http://127.0.0.1:{KS[n][0]}", auth=False)
        time.sleep(6)
        assert ks("A")["ha"]["role"] == "active" and ks("B")["ha"]["role"] == "standby", (ks("A")["ha"], ks("B")["ha"])
        assert ks("B")["ha"]["peer"]["via_units"], ks("B")["ha"]
        for n in ("A", "B"):
            req("POST", "/test/peer_link", {"up": True}, base=f"http://127.0.0.1:{KS[n][0]}", auth=False)
        print("ok  link between the controllers cut: the units vouch for A, B stays standby (no split brain)")

        # WAN lost: site trunking on the controller
        stop("central")
        wait(lambda: ks("A")["mode"] == "site_trunking", 20, "controller site trunking")
        wait(lambda: any(n["text"] == "SITE TRUNKING" for n in pi("pi1")["notifications"]), 10, "radios told")
        assert pi("pi1")["mode"] == "wide_area"     # the unit still works through the controller
        b = played()
        key(PI["pi1"], ids["H-1"], 1.2, 1001)
        wait(lambda: played()["H-2"] - b["H-2"] >= 55, 15, "local call across units")
        assert played()["H-3"] - b["H-3"] < 25, (played(), b)      # TG 200: at most a site-trunking tone
        wait(lambda: ks("A")["pending_logs"] >= 1, 10, "local call log")
        print("ok  WAN lost: controller A runs the site -- unit 1 heard on unit 2's channel, radios told SITE TRUNKING")

        start_central()
        wait(lambda: ks("A")["mode"] == "wide_area", 30, "wide area")
        wait(lambda: any(c["site_trunking"] and c["source_site_id"] == 1 for c in req("GET", "/api/calls")), 20, "logs up")
        wait(lambda: any(n["text"] == "WIDE AREA RESTORED" for n in pi("pi1")["notifications"]), 10, "radios told")
        print("ok  WAN back: wide area, the site-trunking call log reached the server")

        stop("ksA", kill=True)
        stop("ksB", kill=True)
        wait(lambda: pi("pi1")["mode"] == "site_trunking", 30, "unit falls back")
        print("ok  both controllers gone: the units fall back to their own site trunking")
        print("\nALL KEYSTONE LAB TESTS PASSED")
        ok = True
    finally:
        for n in list(procs):
            stop(n)
        if not ok:
            for name in sorted(os.listdir(tmp)):
                if name.endswith(".log"):
                    with open(os.path.join(tmp, name), errors="replace") as f:
                        print(f"----- {name}\n" + "".join(f.readlines()[-20:]))
        if os.getenv("KEEP") is None:
            shutil.rmtree(tmp, ignore_errors=True)
        else:
            print("logs in", tmp)


if __name__ == "__main__":
    main()
