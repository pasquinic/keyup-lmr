# KeyUp active-active cluster

Run several KeyUp servers at once. Each server takes its own share of edges, PoC phones and
dispatch consoles. Voice and data are simulcast to every server, so a call is heard everywhere no
matter which server its talker is on. If a server fails, its clients move to the others within
seconds, and the database fails over automatically. You can add servers at any time.

```
            ┌────────── ks1 (site A) ──────────┐        ┌────────── ks2 (site B) ──────────┐
 edges ──WG─►  router · PostgreSQL (primary)   ◄══mesh══►  router · PostgreSQL (replica)   ◄─WG── edges
 phones ────►  recorder · web UI               │  (WG)  │  recorder · web UI               ◄──── consoles
            └──────────────────▲───────────────┘        └───────────────▲──────────────────┘
                               ║ mesh (WireGuard): control link + simulcast voice + replication
                     ┌─────────╨─────────┐
                     │ ks3 or a witness   │  third place: lets either site take over the database
                     └────────────────────┘
```

## How it works

**Mesh.** The servers form a full mesh inside their WireGuard interfaces:
- node 1 keeps the hub address `10.77.0.1`;
- node *N* gets `10.77.255.N`.

Each pair of servers shares one authenticated control link (HMAC with the cluster secret). Voice
frames travel over UDP on the voice port.

**Simulcast.** A call that starts on one server goes to every other server in the codec it was
received in. Each server then delivers it to its own sites, phones, consoles and SIP calls. A server
transcodes only for its own endpoints, so a server needs DVSI hardware only if its own endpoints need
a conversion. Talkback from a site on another server during hang time takes over the same call.

**Floor control is optimistic.** A server grants a key-up at once; it never waits on the WAN. If two
servers grant the same talkgroup (or patch) at the same moment, every server picks the same winner:
1. higher priority;
2. then the earlier key-up;
3. then the lower server number.

The losing talker is preempted, just as a higher-priority call would preempt them. If the network
splits, each side keeps working on its own, and the two sides merge again when the link returns.

**Data.** These are shared across servers:
- affiliations (affiliated-only routing works across the cluster);
- site moves;
- configuration changes made in the web UI of any server;
- emergency flags, which travel with the call.

**Recording.** The server where a call started (its *owner*) does three things:
- it records the call, including talkback that came in through other servers;
- it writes the call record;
- it ships the recording to your recording server, if one is configured.

When the call ends, the owner copies the file to every other server, so any server can play it. If
the owner dies in the middle of a call, the part already recorded stays on the owner and is not
copied.

**Database.** Each full server runs its own PostgreSQL:
- **Primary and replicas.** One copy is the primary and takes all writes. The others are streaming
  replicas, used for reads and kept ready to take over.
- **Writes never hold up voice.** Call records, last-seen times and site status go through a write
  queue. If the primary is unreachable, the writes wait in that queue and land after the failover.
- **Failover.** The primary is chosen by majority vote, with an increasing *epoch* number. If the
  primary has been gone for `CLUSTER_FAILOVER_AFTER_S` (default 8 s), the reachable server with the
  most replicated data asks the others for votes. With a majority, it promotes its replica, and the
  other servers start following it. In the lab, a takeover finished about 7 s after the primary
  failed.
- **Fencing.** A primary that cannot see a majority for 5 s makes its database read-only. So a
  network split can never produce two writable databases.
- **A returning old primary** is rewound (`pg_rewind`) into a replica of the new one. If the rewind
  fails, it copies the whole database again.
- **Replication is asynchronous.** Writes made in the last moment before a primary dies can be lost.
  Calls are never affected.

**Quorum.**
- **Three or more servers:** any one can fail.
- **Two sites:** add a **witness** at a third place. A witness is a tiny server that only votes; a
  Raspberry Pi is enough. Without a witness, losing either site stops database failover. Calls still
  keep working, and writes queue until the primary is back.

**Clients and failover.**
- **Edges** get the server list and a WireGuard peer for every server. If their server drops, they
  move to the next one in about 1–5 s, well before site trunking starts.
- **Phones** get the list of the servers' public URLs and move to the next server if theirs drops.
- **Consoles** get the list and a tunnel peer for each server. They try the next server through the
  tunnel first, then over HTTPS.
- **Load balancing:** a server with at least 2 more sites (or phones and consoles) than the least
  loaded server sends new clients there.
- **Draining** (Cluster page → Drain) hands all of a server's clients to the others. Use it before
  maintenance.

## Set up

### 1. Turn the first server into a cluster

On your existing server (its data is kept), add the following to `.env`:

```
COMPOSE_FILE=docker-compose.yml:docker-compose.cluster.yml
NODE_NAME=ks1
NODE_PUBLIC_URL=https://ks1.example.com
NODE_WG_ENDPOINT=ks1.example.com:51820
```

Then run:

```bash
git pull && docker compose up -d --build --remove-orphans
```

- The database now runs under the KeyUp supervisor (`deploy/pg/keyup-pg.sh`) and listens inside the
  mesh.
- The server becomes node 1, the primary, at epoch 1.
- Your edges keep working unchanged.
- This needs Docker Compose v2.24 or newer.

### 2. Add servers

Prepare the new server:
1. Install the new server like the first one (README → Deploy the central server).
2. Use the **same `POSTGRES_PASSWORD`** as the first server.
3. Give it its own `PUBLIC_HOSTNAME`.

On the first server, open **Cluster → Add server**. It shows four lines. Add them to the new
server's `.env`, together with:

```
COMPOSE_FILE=docker-compose.yml:docker-compose.cluster.yml
NODE_NAME=ks2
NODE_PUBLIC_URL=https://ks2.example.com
NODE_WG_ENDPOINT=ks2.example.com:51820
```

Then run `docker compose up -d --build`. The new server then:
1. joins with the one-time token;
2. copies the database from the primary;
3. links into the mesh.

It appears on the Cluster page within a minute.

**Witness:** choose **Add witness** instead and set `CLUSTER_ROLE=witness`. Run only the server
container, `docker compose up -d central`. A witness needs no database, no Caddy and no DVSI
hardware.

### 3. Firewall

Run on every server:

```bash
sudo ufw allow 51820/udp                                            # WireGuard: edges, consoles, other servers
sudo ufw allow in on wg-lmr to any port 8080,5432 proto tcp         # mesh: control link, database replication
sudo ufw allow in on wg-lmr to any port 50000 proto udp             # mesh: simulcast voice, edges
```

Port 5432 must **never** be reachable from outside the tunnel.

### 4. Clients

- **Edges:** nothing to do. They learn the server list from the server they are on.
- **Phones:** nothing to do. They learn the server list from their server, and they keep it across
  restarts.
- **Consoles:** update to console build 1.0.9 or newer. They learn the list at their next login.
  Their tunnel gains a peer for each server; the KeyUp Tunnel service applies it.

## Operating

**Cluster page.** It shows, for each server:
- whether its link is up, and the round-trip time;
- its database role (primary, replica, read-only, or witness) and replication position;
- its sites, phones/consoles and active calls.

At the top it also shows the epoch, whether the cluster has a majority, and how many database
writes are waiting.

**Maintenance.** Drain the server first, wait until its sites have moved, then stop it. If it is the
primary, the database fails over when it stops. When it comes back, it rejoins as a replica.

**Removing a server:** switch it off, then click **Remove** on the Cluster page. You cannot remove
the primary; fail over first by stopping it.

**Settings** (`.env`):

| Setting | Meaning |
|---|---|
| `CLUSTER_FAILOVER_AFTER_S` | how long the primary may be gone before a takeover (default 8) |
| `CLUSTER_ROLE` | `full` or `witness` |
| `NODE_MESH_HOST` | this server's address inside the mesh (default: its WireGuard hub address) |
| `PG_PORT` | the database port (default 5432) |

## Limits

- **WAN latency.** Simultaneous key-ups on two servers are resolved after one control-link round
  trip, so the losing talker may hear their talk-permit for up to that long before being preempted.
  Listeners on other servers hear the winner after up to one control-link delay; frames that arrive
  before the call start are held back until the call start decides.
- **Partitions.** During a network split, each side runs its own calls. A talkgroup can then carry
  two different calls, one on each side, until the link returns.
- **Joining.** A new server must reach the primary over the mesh to copy the database, so its
  WireGuard endpoint must be reachable from the other servers.
- **Draining** moves clients over within seconds, so calls on that server are cut once.
- **Not certified** for public-safety or life-safety use.

## Tests

`tests/lab_cluster_e2e.py` runs three servers, each with its own real PostgreSQL 16, plus three
simulated sites, with a simulated 150 ms WAN delay on the control links. It checks:
- joining with tokens and starting replication;
- simulcast across servers, and talkback through another server;
- a single call record, written by the owner;
- recording copies;
- simultaneous key-ups on two servers;
- killing the primary: automatic failover, the site moving to another server, and a call record
  made during the failover surviving;
- the old primary rejoining as a replica through `pg_rewind`;
- fencing when a primary loses the majority.

It needs root, to run PostgreSQL as the `postgres` user.
