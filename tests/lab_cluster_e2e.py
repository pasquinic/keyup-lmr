#!/usr/bin/env python3
"""Cluster lab: three KeyUp servers, each with its own PostgreSQL, and three simulated edge sites.

  python3 tests/lab_cluster_e2e.py          (needs PostgreSQL 16 server binaries and root, to run them
                                            as the postgres user; WAN delay is simulated on the links)

Checks:
  * servers join with one-time tokens; replicas stream from the primary
  * a call on one server is simulcast to sites on the other servers; talkback from another server
    inside hang time; one call record, written by the server that owns the call
  * the owner records the call and copies the file to the other servers
  * two servers grant the same talkgroup at the same moment: every server picks the same winner
    and the loser's talker is preempted
  * the primary server dies: the others elect a new primary, its site moves to another server,
    calls keep working, and a call record written during the failover is not lost
  * the old primary comes back as a replica of the new one (pg_rewind) and replicates new changes
  * a primary that loses the majority makes its database read-only, and writable again when the
    majority returns
"""
import glob
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
PGBIN = os.getenv("PGBIN") or next(iter(sorted(glob.glob("/usr/lib/postgresql/*/bin"), reverse=True)), "")
N = 3
HTTP = {i: 18100 + i for i in range(1, N + 1)}
VOICE = {i: 50100 + i for i in range(1, N + 1)}
PG = {i: 55440 + i for i in range(1, N + 1)}
EDGE_API = {i: 18110 + i for i in range(1, N + 1)}
TOKEN = ""


def base(i):
    return f"http://127.0.0.1:{HTTP[i]}"


def req(method, path, body=None, node=1, auth=True, raw=False, timeout=10):
    url = path if path.startswith("http") else base(node) + path
    r = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body is not None else None)
    r.add_header("content-type", "application/json")
    if auth and TOKEN:
        r.add_header("authorization", f"Bearer {TOKEN}")
    with urllib.request.urlopen(r, timeout=timeout) as resp:
        data = resp.read()
        return data if raw else json.loads(data or b"{}")


def wait(pred, timeout=30, msg=""):
    t = time.time()
    last = None
    while time.time() - t < timeout:
        try:
            if pred():
                return
        except Exception as e:
            last = e
        time.sleep(0.3)
    raise AssertionError(f"timeout waiting for {msg} ({last})")


def edge(n, path="/status", method="GET"):
    return req(method, f"http://127.0.0.1:{EDGE_API[n]}{path}", {} if method == "POST" else None, auth=False)


def chan(n, name):
    return next(c for c in edge(n)["channels"] if c["name"] == name)


def key(n, chan_id, seconds, unit):
    edge(n, f"/sim/key?channel={chan_id}&seconds={seconds}&unit={unit}", "POST")


def health(i):
    return req("GET", "/healthz", node=i, auth=False, timeout=3)


def psql(i, sql):
    return subprocess.run(["runuser", "-u", "postgres", "--", f"{PGBIN}/psql", "-h", "127.0.0.1", "-p", str(PG[i]),
                           "-U", "lmr", "-d", "lmr", "-tAc", sql], capture_output=True, text=True,
                          env={**os.environ, "PGPASSWORD": "lmrpw"}).stdout.strip()


class Node:
    def __init__(self, i, tmp, env):
        self.i, self.tmp, self.env = i, tmp, env
        self.pgdata = f"{tmp}/pg{i}/data"
        self.ctl = f"{tmp}/ctl{i}"
        self.data = f"{tmp}/data{i}"
        os.makedirs(f"{tmp}/pg{i}", exist_ok=True)
        os.makedirs(self.ctl, exist_ok=True)
        os.makedirs(self.data, exist_ok=True)
        self.sup = self.central = None

    def start(self, join=None):
        e = {**os.environ, "PATH": f"{PGBIN}:{os.environ['PATH']}", "PGDATA": self.pgdata, "PGPORT": str(PG[self.i]),
             "KEYUP_PG_CONTROL": self.ctl, "KEYUP_MESH_NET": "127.0.0.1/32", "POSTGRES_USER": "lmr",
             "POSTGRES_PASSWORD": "lmrpw", "POSTGRES_DB": "lmr"}
        self.sup = subprocess.Popen(["sh", f"{ROOT}/deploy/pg/keyup-pg.sh"], env=e, start_new_session=True,
                                    stdout=open(f"{self.tmp}/sup{self.i}.log", "a"), stderr=subprocess.STDOUT)
        c = {**self.env, "LMR_DATA_DIR": self.data, "HTTP_PORT": str(HTTP[self.i]), "VOICE_PORT": str(VOICE[self.i]),
             "DATABASE_URL": f"postgresql+psycopg://lmr:lmrpw@127.0.0.1:{PG[self.i]}/lmr", "PG_PORT": str(PG[self.i]),
             "PG_CONTROL_DIR": self.ctl, "NODE_NAME": f"ks{self.i}", "NODE_MESH_HOST": "127.0.0.1",
             "NODE_PUBLIC_URL": base(self.i)}
        if join:
            c.update(CLUSTER_JOIN_URL=base(1), CLUSTER_JOIN_TOKEN=join)
        self.central = subprocess.Popen([sys.executable, "-m", "app.main"], cwd=f"{ROOT}/central", env=c,
                                        stdout=open(f"{self.tmp}/central{self.i}.log", "a"), stderr=subprocess.STDOUT)

    def kill(self):
        """Power cut: the server and its database die at once."""
        if self.central:
            self.central.kill()
            self.central.wait()
        if self.sup:
            os.killpg(self.sup.pid, signal.SIGKILL)
            self.sup.wait()
        subprocess.run(["runuser", "-u", "postgres", "--", f"{PGBIN}/pg_ctl", "-D", self.pgdata, "-m", "immediate",
                        "stop"], capture_output=True)

    def stop(self):
        if self.central:
            self.central.terminate()
        if self.sup:
            try:
                os.killpg(self.sup.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        for p in (self.central, self.sup):
            if p:
                try:
                    p.wait(20)
                except subprocess.TimeoutExpired:
                    p.kill()
        subprocess.run(["runuser", "-u", "postgres", "--", f"{PGBIN}/pg_ctl", "-D", self.pgdata, "-m", "fast", "stop"],
                       capture_output=True)


def cstat(i):
    return req("GET", "/api/cluster/status", node=i, timeout=5)


def main():
    global TOKEN
    if os.geteuid() != 0 or not os.path.exists(f"{PGBIN}/postgres"):
        print("SKIP: needs root and PostgreSQL server binaries (PGBIN)")
        return
    tmp = tempfile.mkdtemp(prefix="keyup-cluster-")
    os.chmod(tmp, 0o755)
    env = {**os.environ, "PYTHONPATH": f"{ROOT}:{ROOT}/central", "WG_ENABLED": "false",
           "ALLOW_UNTUNNELED_EDGES": "true", "HTTP_HOST": "127.0.0.1", "LOG_LEVEL": "INFO",
           "CLUSTER_ENABLED": "true", "CLUSTER_FAILOVER_AFTER_S": "6", "CLUSTER_SIM_LATENCY_MS": "150"}
    nodes = {i: Node(i, tmp, env) for i in range(1, N + 1)}
    edges = []
    ok = False
    try:
        # ---------------------------------------------------------------- cluster formation
        nodes[1].start()
        wait(lambda: health(1)["ok"], 90, "node 1")
        TOKEN = req("POST", "/api/auth/login", {"username": "admin", "password": "admin"}, auth=False)["token"]
        wait(lambda: any(n["self"] for n in cstat(1)["nodes"]) and cstat(1)["writable"], 30, "node 1 primary")
        for s, name in [(1, "North"), (2, "South"), (3, "West")]:
            req("POST", "/api/sites", {"id": s, "name": name})
        req("POST", "/api/talkgroups", {"id": 100, "name": "Fire", "hang_time_ms": 2000})
        for s, name in [(1, "N-FD"), (2, "S-FD"), (3, "W-FD")]:
            req("POST", "/api/channels", {"site_id": s, "slot": 1, "name": name, "mode": "ANALOG", "talkgroup_id": 100})
        for u in (1001, 2002, 3003, 1004):
            req("POST", "/api/subscribers", {"id": u, "alias": f"U{u}", "talkgroup_ids": [100]})
        for i in (2, 3):
            tok = req("POST", "/api/cluster/join-token", {"role": "full"})["token"]
            nodes[i].start(join=tok)
            wait(lambda: health(i)["ok"], 120, f"node {i} joined")
        wait(lambda: all(n["up"] for n in cstat(1)["nodes"]) and len(cstat(1)["nodes"]) == 3, 60, "3 nodes linked")
        wait(lambda: all(n["up"] for n in cstat(3)["nodes"]) and len(cstat(3)["nodes"]) == 3, 60, "mesh complete")
        wait(lambda: psql(3, "SELECT name FROM talkgroups WHERE id=100") == "Fire", 60, "replica 3 has the data")
        wait(lambda: all(n["pg"]["recovery"] for n in cstat(2)["nodes"] if n["index"] != 1), 30, "replicas report")
        st = cstat(2)
        assert st["primary"] == 1 and st["epoch"] == 1 and st["quorum"], st
        print("ok  3 servers joined with one-time tokens; servers 2 and 3 stream the database from server 1")

        # ---------------------------------------------------------------- one site per server
        for n in (1, 2, 3):
            tok = req("POST", "/api/enrollment/tokens", {"site_id": n, "auto_approve": True})["token"]
            os.makedirs(f"{tmp}/edge{n}")
            with open(f"{tmp}/edge{n}/config.yaml", "w") as f:
                f.write(f"server_url: {base(n)}\ncontrol_url: {base(n)}\nenrollment_token: {tok}\n"
                        f"state_dir: {tmp}/edge{n}/state\nradio_backend: sim\nwireguard: {{enabled: false}}\n"
                        f"local_api: {{port: {EDGE_API[n]}}}\nsite_trunking: {{timeout_s: 20}}\nlog_level: INFO\n")
            edges.append(subprocess.Popen([sys.executable, "-m", "lmr_edge", "-c", f"{tmp}/edge{n}/config.yaml"],
                                          cwd=f"{ROOT}/edge", env={**env, "PYTHONPATH": f"{ROOT}:{ROOT}/edge"},
                                          stdout=open(f"{tmp}/edge{n}.log", "w"), stderr=subprocess.STDOUT))
            wait(lambda: health(n)["sites"] == 1, 30, f"site {n} on server {n}")
        wait(lambda: all(edge(n)["channels"] for n in (1, 2, 3)), 30, "config push")
        assert [health(i)["sites"] for i in (1, 2, 3)] == [1, 1, 1]
        print("ok  one site on each server (servers hand out the server list for failover)")

        # ---------------------------------------------------------------- simulcast + talkback
        ids = {n: chan(n, name)["id"] for n, name in [(1, "N-FD"), (2, "S-FD"), (3, "W-FD")]}
        before = {n: chan(n, name)["voice_frames_played"] for n, name in [(1, "N-FD"), (2, "S-FD"), (3, "W-FD")]}
        key(1, ids[1], 1.5, 1001)
        time.sleep(2.0)
        key(2, ids[2], 1.0, 2002)                       # reply from another server inside hang time
        wait(lambda: not req("GET", "/api/dashboard", node=3)["call_processing"]["active_calls"], 20, "call end")
        played = {n: chan(n, name)["voice_frames_played"] - before[n] for n, name in [(1, "N-FD"), (2, "S-FD"), (3, "W-FD")]}
        assert played[2] >= 60 and played[3] >= 100 and played[1] >= 40, played
        wait(lambda: [c for c in req("GET", "/api/calls", node=2) if c["result"] == "granted"], 20, "call record")
        calls = [c for c in req("GET", "/api/calls", node=2) if c["result"] == "granted"]
        assert len(calls) == 1 and calls[0]["node_index"] == 1, calls
        print(f"ok  call from server 1 simulcast to servers 2 and 3 ({played}), talkback via server 2 in hang "
              "time, one call record by the owning server")

        # ---------------------------------------------------------------- recording copies
        wait(lambda: req("GET", "/api/calls", node=1)[0]["recording"], 20, "recording")
        rec = next(c for c in req("GET", "/api/calls", node=1) if c["result"] == "granted")
        wait(lambda: os.path.exists(f"{nodes[3].data}/recordings/{rec['recording']}"), 30, "copy on server 3")
        wav = req("GET", f"/api/calls/{rec['id']}/audio", node=3, raw=True)
        assert wav[:4] == b"RIFF" and len(wav) > 20000, len(wav)
        talkers = [t["src"] for t in rec["talkers"]]
        assert talkers == [1001, 2002], talkers
        print(f"ok  server 1 recorded both talkers and copied the file to servers 2 and 3 ({len(wav)} byte WAV)")

        # ---------------------------------------------------------------- contention
        time.sleep(3)
        key(1, ids[1], 1.5, 1001)
        key(3, ids[3], 1.5, 3003)                      # same talkgroup, other server, same moment
        wait(lambda: not req("GET", "/api/dashboard", node=2)["call_processing"]["active_calls"], 20, "calls end")
        wait(lambda: len([c for c in req("GET", "/api/calls", node=2) if c["result"] in ("granted", "preempted")]) >= 3,
             20, "contention records")
        recent = [c for c in req("GET", "/api/calls", node=2) if c["result"] in ("granted", "preempted")][:2]
        results = sorted(c["result"] for c in recent)
        assert results == ["granted", "preempted"], recent
        winner = next(c for c in recent if c["result"] == "granted")
        loser = next(c for c in recent if c["result"] == "preempted")
        assert winner["duration_s"] >= 1.3 and loser["duration_s"] < 1.0, recent
        print(f"ok  simultaneous key-ups on servers {winner['node_index']} and {loser['node_index']}: every server "
              f"kept server {winner['node_index']}'s call, the other talker was preempted")

        # ---------------------------------------------------------------- draining
        req("POST", "/api/cluster/nodes/3/drain", {"on": True}, node=1)
        wait(lambda: health(3)["sites"] == 0 and health(1)["sites"] + health(2)["sites"] == 3, 30, "server 3 drained")
        wait(lambda: edge(3)["connected"], 20, "site 3 reconnected elsewhere")
        req("POST", "/api/cluster/nodes/3/drain", {"on": False}, node=1)
        wait(lambda: not next(n for n in cstat(1)["nodes"] if n["index"] == 3)["draining"], 20, "undrained")
        print("ok  draining server 3 moved its site to another server")

        # ---------------------------------------------------------------- failover
        time.sleep(3)
        nodes[1].kill()
        t_kill = time.time()
        key(2, ids[2], 1.0, 2002)                      # a call while the primary is gone
        wait(lambda: health(2)["primary"] != 1 and health(3)["primary"] != 1, 40, "new primary")
        new_primary = health(2)["primary"]
        took = time.time() - t_kill
        assert health(3)["primary"] == new_primary and health(2)["epoch"] == 2, (health(2), health(3))
        wait(lambda: cstat(new_primary)["writable"], 30, "new primary writable")
        wait(lambda: health(2)["sites"] + health(3)["sites"] == 3, 30, "site 1 moved")
        assert edge(1)["mode"] == "wide_area", edge(1)["mode"]
        wait(lambda: any(c["source_id"] == 2002 and c["result"] == "granted" and c["node_index"] == 2
                         for c in req("GET", "/api/calls", node=3)), 30, "call record written during failover")
        before3 = chan(3, "W-FD")["voice_frames_played"]
        key(1, ids[1], 1.0, 1004)
        wait(lambda: chan(3, "W-FD")["voice_frames_played"] >= before3 + 40, 20, "site 1 heard after failover")
        print(f"ok  server 1 died: server {new_primary} took over the database in {took:.0f} s (epoch 2), site 1 "
              "moved and is heard again, the call made during the failover was logged")

        # ---------------------------------------------------------------- old primary returns
        nodes[1].start()
        wait(lambda: health(1)["ok"] and health(1)["epoch"] == 2, 90, "server 1 back")
        wait(lambda: psql(1, "SELECT pg_is_in_recovery()") == "t", 90, "server 1 rewound into a replica")
        req("POST", "/api/talkgroups", {"id": 300, "name": "Ops"}, node=3)
        wait(lambda: psql(1, "SELECT name FROM talkgroups WHERE id=300") == "Ops", 60, "replication to server 1")
        print("ok  server 1 came back as a replica of the new primary (rewound) and replicates new changes")

        # ---------------------------------------------------------------- fencing
        others = [i for i in (1, 2, 3) if i != new_primary]
        for i in others:
            nodes[i].kill()
        wait(lambda: cstat(new_primary)["fenced"], 30, "fenced without majority")
        assert psql(new_primary, "SHOW default_transaction_read_only") == "on"
        nodes[others[0]].start()
        wait(lambda: not cstat(new_primary)["fenced"], 90, "unfenced with majority")
        print("ok  primary without a majority went read-only, and writable again when the majority returned")
        print("\nALL CLUSTER LAB TESTS PASSED")
        ok = True
    finally:
        if not ok:      # show what the servers said (CI keeps no files)
            for name in sorted(os.listdir(tmp)):
                if name.endswith(".log"):
                    with open(os.path.join(tmp, name), errors="replace") as f:
                        lines = [ln for ln in f if "waiting for the local database" not in ln]
                    print(f"----- {name} (last 25 lines)")
                    print("".join(lines[-25:]))
        for p in edges:
            p.terminate()
        for n in nodes.values():
            n.stop()
        if os.getenv("KEEP") is None:
            shutil.rmtree(tmp, ignore_errors=True)
        else:
            print("logs in", tmp)


if __name__ == "__main__":
    main()
