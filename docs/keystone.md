# Keystone — KeyUp Site Controller (KSC)

Keystone makes a radio site redundant at the edge. A site gets **two Keystone controllers**. Each one
is a container on its own router or switch (MikroTik with RouterOS 7 containers, or any Linux server
with Docker).

Every **channel unit** connects to both controllers, one through each of its two network ports. A
channel unit is a Raspberry Pi running a channel: an audio base radio today, or an MMDVM board in the
next phase.

```
                         ┌──────────────────── LMR site ─────────────────────┐
  KeyUp servers ◄─WAN 1──┤ Router A ─ Keystone A (active, priority 100)      │
   (cluster)             │    │  ▲ peer link                                 │
                         │    │  ▼                                           │
  KeyUp servers ◄─WAN 2──┤ Router B ─ Keystone B (standby, priority 50)      │
                         │    LAN A (eth0)        LAN B (eth1)               │
                         │      │                   │                        │
                         │   ┌──┴───────────────────┴──┐                     │
                         │   │ Pi "ch1"  MMDVM / radio │  × each channel     │
                         │   └─────────────────────────┘                     │
                         └───────────────────────────────────────────────────┘
```

## What it does

**1. A single, redundant link to the KeyUp servers**

The active controller is the site's edge device on the KeyUp servers, so the servers see one site, as
before. The channel units never reach the WAN.

Each controller has its own WireGuard tunnel over its router's WAN, which can be a different ISP. In a
KeyUp cluster the controller fails over between servers just as an edge does.

**2. Session border control**

All traffic between the site and the WAN passes through the controller, which:
- **Checks units:** each unit must present the site secret.
- **Checks every message and frame:** it must come from a known unit, on its own channel, for a call
  that unit was granted.
- **Limits frame rates** per unit and call, against floods.
- **Caps concurrent WAN calls** (`sbc.max_network_calls`, to protect a thin backhaul). A call over the
  cap is denied with `site_capacity`.
- **Marks traffic with DSCP for QoS:** EF for voice, CS3 for signalling.
- **Hides the site's layout:** the servers see one device per controller, whatever is inside the site.

**3. Site trunking for the whole site**

If the WAN or the KeyUp servers are lost for `site_trunking.timeout_s`, the active controller runs the
site itself. Without a controller, each Pi could only repeat its own channels. The controller handles:
- calls between all channels of the site, across every Pi;
- floor control, hang time and talkback;
- priority and emergency preemption;
- talkgroup and radio permissions, from the last configuration it received.

Radios hear and see **SITE TRUNKING**. Every local call is logged and the log is uploaded when the WAN
returns. The standby holds a copy of the configuration and the unsent log, so a failover loses neither.

**4. High availability**

| Event | What happens |
|---|---|
| Active controller or its router dies | standby takes over in ~4 s; the units move to it |
| Active controller's WAN fails, the other's works | the site moves to the controller with the working WAN (5 s) |
| Controller A returns | it takes the site back after `preempt_after_s` (set `preempt: false` to stay put) |
| The direct link between the controllers breaks | nothing changes: the units still see both and vouch for the active one |
| Both controllers gone | each unit falls back to its own site trunking (local repeat), as before Keystone |

**Avoiding split brain.** Each controller polls the other over the peer link. Every second, each unit
tells both controllers which controllers it can reach, and which one says it is active.

A controller becomes active alone only if neither it nor any unit can see the other controller. If both
ever claim active, the lower priority yields at once.

**Calls during a failover.** Calls in progress are cut once. Radios key again on the new controller.

## Set up

### KeyUp server (web UI)

1. **Sites → edit the site → tick "Keystone site".** The site then accepts two active edge devices
   (the two controllers) instead of one.
2. **Channels:** set each channel's **Keystone unit** to the name of the Pi that runs it (for example
   `ch1`). Each unit gets only its own channels.
3. **Edge Devices:** create **two** enrollment tokens for the site, one per controller.

### Controllers

Make the site secret once and use it on both controllers and every unit:

```bash
openssl rand -hex 16
```

Copy `keystone/keystone.example.yaml` to `/etc/keystone/keystone.yaml` on each controller:

| Setting | Controller A | Controller B |
|---|---|---|
| `name` | `A` | `B` |
| `priority` | `100` | `50` |
| `peer_urls` | B's addresses | A's addresses |
| `enrollment_token` | one token | the other token |

On both, also set `server_url` and the same `lan_secret`.

**Linux server (Docker):**

```bash
docker build -f keystone/Dockerfile -t keyup-keystone .
docker run -d --name keystone --restart unless-stopped --network host --cap-add NET_ADMIN \
  -v /etc/keystone:/etc/keystone -v keystone-state:/var/lib/keystone keyup-keystone
```

**MikroTik (RouterOS 7 with the container package; arm64, arm or x86 models with storage):**

1. **Get the image.** In GitHub Actions, open **Keystone · container images** and download the tar for
   your router's CPU (`keystone-arm64.tar`, for example RB5009 / CCR2004). Or build it with
   `docker buildx … --platform linux/arm64` (see the Dockerfile).
2. **Copy the files to the router.** Copy the tar to the router's disk. Put `keystone.yaml` on the disk
   too, then mount it in step 4.
3. **Set the tunnel up in RouterOS itself.** Containers on RouterOS cannot run WireGuard, so:
   - set `wireguard.enabled: false` in `keystone.yaml`;
   - enroll once by running the container with `--routeros-wg`;
   - paste the RouterOS commands it prints (WireGuard interface, peers, routes to the KeyUp servers).
4. **Add the container.** Create a veth with an address on both site LANs, or route the LANs to it.
   Then run `/container add file=keystone-arm64.tar interface=veth1 mounts=keystone-etc,keystone-state
   start-on-boot=yes`, and give the container's veth a route to the KeyUp tunnel.
5. **Open the firewall.** Allow TCP 8091 and UDP 50010 from both site LANs and the peer link.

### Channel units (Pis with two network ports)

Give each port its own site LAN:
- `eth0` on router A's LAN;
- `eth1` on router B's LAN.

The Pi needs no default route: it talks only to the controllers. Then set
`/etc/lmr-edge/config.yaml`:

```yaml
keystone:
  urls: [http://10.10.1.1:8091, http://10.10.2.1:8091]   # controller A via eth0, controller B via eth1
  unit: ch1                                              # the "Keystone unit" of its channels
  secret: <site secret>
radio_backend: gpio                                      # or mmdvm (next phase)
wireguard: {enabled: false}
site_trunking: {timeout_s: 15}                           # own fallback if both controllers are gone
```

**Both controller addresses should be reachable over both ports** (routers A and B linked on each LAN)
so a unit can always reach either controller. A unit that is not enrolled with the servers doesn't
need to be: the controllers are.

## Status

- **Each controller** answers `http://<controller>:8091/status` with its role, peer, units, local calls,
  WAN calls, unsent log and counters.
- **On the KeyUp server**, the **Network** page shows the site's active controller, its peer and its
  units, and every channel of every unit.

## Next phase: MMDVM and KeyUp control channel

The MMDVM driver for the channel units, and KeyUp's own control channel (P25, DMR Tier III and NXDN
trunking, with the controller assigning voice channels), come next. In your drawing, channel 1 is the
control channel and channels 2–5 are the backups the controller moves it to. The controller already
runs every channel of the site, so that is where the control channel logic will live.

## Tests

`tests/lab_keystone_e2e.py` runs a KeyUp server, controllers A and B, two dual-homed channel units, and
a second ordinary site. It checks:
- the election, and each unit getting only its own channels;
- wide-area calls through the controller;
- refusal of a wrong site secret, and the WAN call cap;
- controller A dying (takeover in ~4 s) and A returning (preempt);
- the peer link breaking without split brain;
- site trunking across units, and the log upload afterwards;
- unit fallback when both controllers are gone.

It also runs in CI.
