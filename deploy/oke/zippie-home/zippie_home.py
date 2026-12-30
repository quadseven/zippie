#!/usr/bin/env python3
"""Zippie home exit server: WireGuard multipath endpoint + NAT + client provisioning.

Run on a machine at home that can reach the internet via a home uplink and accept UDP
port-forwards from your gateway.

Each travel path is a distinct WireGuard peer (own key + tunnel IP) so return
traffic is not collapsed onto a single endpoint the way a shared peer would be.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any


DEFAULT_STATE = Path("/var/lib/zippie-home")
DEFAULT_WG_DIR = Path("/etc/wireguard")
DEFAULT_PATH_NAMES = ("starlink", "tmobile", "verizon", "spare")
CLIENT_PROFILES: dict[str, tuple[str, ...]] = {
    "gl-mt3000": ("ethernet", "hotspot", "hotspot-2ghz"),
}
TRANSPORT_ENV_FILENAME = "transport.env"


def run(
    args: list[str], check: bool = True, input_text: str | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args, check=check, text=True, capture_output=True, input=input_text
    )


def which(name: str) -> str | None:
    return shutil.which(name)


def gen_keypair() -> tuple[str, str]:
    if which("wg"):
        priv = run(["wg", "genkey"]).stdout.strip()
        pub = run(["wg", "pubkey"], input_text=priv + "\n").stdout.strip()
        return priv, pub
    priv = base64.b64encode(secrets.token_bytes(32)).decode()
    pub = base64.b64encode(secrets.token_bytes(32)).decode()
    return priv, pub


def ensure_root() -> None:
    if os.geteuid() != 0 and os.environ.get("ZIPPIE_ALLOW_NONROOT") != "1":
        sys.exit(
            "zippie-home must run as root (or set ZIPPIE_ALLOW_NONROOT=1 for dry tests)"
        )


def state_dir() -> Path:
    return Path(os.environ.get("ZIPPIE_HOME_STATE", str(DEFAULT_STATE)))


def wg_dir() -> Path:
    return Path(os.environ.get("ZIPPIE_HOME_WG_DIR", str(DEFAULT_WG_DIR)))


def load_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)


def _parse_ports(raw: str) -> list[int] | None:
    """Parse "a,b,c" into ports, or None if ANY of it is unusable.

    All or nothing, deliberately. Accepting the parseable half of
    "51910,notaport,51911" would silently shrink the port set, which drops the
    tunnels using the dropped ports - a quieter version of the same outage a
    wholly-bad value would cause.
    """
    parts = [p.strip() for p in raw.split(",")]
    if not parts or any(not p for p in parts):
        return None
    out: list[int] = []
    for p in parts:
        try:
            n = int(p)
        except ValueError:
            return None
        if not (1 <= n <= 65535):
            return None
        out.append(n)
    return out


# The three keys the ConfigMap owns. Everything else in server.json - keys,
# network, server_address - is state this must never touch.
_ENV_TO_META = (
    ("ZIPPIE_HOME_ENDPOINT", "endpoint"),
    ("ZIPPIE_HOME_PORTS", "ports"),
    ("ZIPPIE_HOME_WAN", "wan_iface"),
)


def _apply_env_config(meta_path: Path, meta: dict[str, Any]) -> None:
    """Reconcile, persist, and SAY SO. Called once from `up`.

    Module level rather than inline in cmd_up because inlining it took cmd_up
    from cyclomatic 14 to 16, over the cap of 15 (Grug Elder on #77). The
    branching belongs to the reconcile, not to the bring-up sequence, and
    cmd_up is already the longest thing in this file.

    Loud on purpose: silently reconfiguring a live home exit is the failure #36
    exists to fix, so a reader must be able to see which key moved and to what
    without diffing the PVC.
    """
    moved = reconcile_env_into_meta(meta)
    if not moved:
        return
    save_json(meta_path, meta)
    for key in moved:
        print(f"config: {key} <- {meta[key]!r} (from the environment)")


def _is_reserved_value(value: str) -> bool:
    """True when `value` can never be a real, resolvable endpoint.

    RFC 2606 / RFC 6761 reserved TLDs and RFC 5737 documentation addresses,
    the same list scripts/deploy-openwrt.sh refuses on the travel-router
    side, so a scrubbed placeholder is caught at both ends of the bond.

    The TLD alternatives are anchored to the end of a label on purpose:
    `\\.example\\b` also matches the perfectly real `host.example-home.net`,
    because a hyphen is a word boundary, and a guard that refuses real
    hostnames is a guard somebody switches off.
    """
    RESERVED = re.compile(
        r"""
        \.(?:invalid|example|test|localhost)(?![A-Za-z0-9-])             # RFC 2606
      | \bexample\.(?:com|net|org)(?![A-Za-z0-9-])                     # RFC 2606
      | \b192\.0\.2\. | \b198\.51\.100\. | \b203\.0\.113\.     # RFC 5737
      | \b2001:0?db8                                           # RFC 3849
      | ^<.*>$                                                 # the 2026-08-29 shape
        """,
        re.VERBOSE | re.IGNORECASE,
    )
    return bool(RESERVED.search(value))


def reconcile_env_into_meta(meta: dict[str, Any]) -> list[str]:
    """Make the ConfigMap authoritative for its three keys. Returns what moved.

    THE CONFIGMAP IS THE CONFIG SURFACE, and until 2026-08-09 it only looked
    like one: those values reached server.json on the FIRST `init` and `init`
    returns early forever after, so editing the ConfigMap and restarting the
    pod changed nothing, silently (#36). That is the same shape as a status
    endpoint reporting a hand-edited version constant, or monitors querying a
    metric nothing emits - a surface a reader reasonably believes.

    CALLED FROM `up`, NEVER FROM `init`. `init --force` is the rekey path; it
    regenerates the server keypair and invalidates every provisioned client
    bundle, and nine peers across three clients are provisioned. Configuration
    has to be changeable without going anywhere near key material, which is the
    same reason infra#2048 moved the conf re-render into `up`.

    ABSENT OR EMPTY MEANS "LEAVE IT ALONE", never "use the default". `init`
    takes --ports with an argparse default, so a pod started without the
    variable would otherwise reset live ports to that default and drop every
    tunnel. A ConfigMap key present with no value is a common shape, so empty
    matters at least as much as missing.
    """
    changed: list[str] = []
    for env_name, meta_key in _ENV_TO_META:
        raw = os.environ.get(env_name)
        if raw is None or not raw.strip():
            continue
        raw = raw.strip()

        if meta_key == "ports":
            value: Any = _parse_ports(raw)
            if value is None:
                # Refuse rather than guess. A typo in a ConfigMap must not be
                # able to drop every tunnel.
                print(f"config: ignoring unusable {env_name}={raw!r}", file=sys.stderr)
                continue
        else:
            value = raw

        # Refuse reserved-for-documentation values. A placeholder like
        # "dns-e.example-home.invalid" parses as a valid endpoint but can never
        # resolve. The live value comes from a Secret, so this is the backstop
        # for a scrub or a typo reaching it: keep what server.json already
        # holds rather than dialling a name RFC 2606 guarantees is dead.
        if isinstance(value, str) and _is_reserved_value(value):
            print(f"config: refusing reserved {env_name}={value!r}", file=sys.stderr)
            print(
                f"config: keeping server.json's {meta_key}={meta.get(meta_key)!r}",
                file=sys.stderr,
            )
            continue

        if meta.get(meta_key) != value:
            meta[meta_key] = value
            changed.append(meta_key)
    return changed


def detect_wan_iface() -> str:
    if not which("ip"):
        return "eth0"
    try:
        proc = run(["ip", "-j", "route", "show", "default"], check=False)
    except FileNotFoundError:
        return "eth0"
    try:
        routes = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError:
        routes = []
    if routes:
        return str(routes[0].get("dev") or "eth0")
    return "eth0"


def _network_prefix(network: str) -> str:
    # "10.66.0.0/24" -> "10.66.0"
    return network.split("/")[0].rsplit(".", 1)[0]


def _redirect_mapping(
    ports: list[int],
    *,
    wg_port: int,
    transport_port: int | None = None,
    transport_public_ports: list[int] | None = None,
) -> dict[int, int]:
    """Decide which local port each public port is redirected to.

    Kept separate from script generation so the ROLLOUT decision is one small
    pure function that can be reasoned about and tested on its own.

    Three shapes, and the middle one is the reason this is a mapping rather
    than a single target:

    route mode        every public port -> the wg ListenPort
    staged rollout    ONE spare public port -> the transport, the rest -> wg
    full packet mode  every public port -> the transport

    The staged shape is what makes deploying the transport safe. The travel router's live
    tunnels only ever dial one port, so handing the transport a spare port
    proves the whole receive path end to end while route mode keeps carrying
    real traffic on its own port, untouched. An all-or-nothing target would
    force a flag day.
    """
    if not transport_port:
        return {p: wg_port for p in ports}
    claimed = set(transport_public_ports) if transport_public_ports else set(ports)
    return {p: (transport_port if p in claimed else wg_port) for p in ports}


def _write_redirect_script(
    sd: Path,
    mapping: dict[int, int],
    *,
    wan_scope: str | None = None,
) -> Path:
    """Generate the idempotent PREROUTING REDIRECT script.

    WHY A REDIRECT AT ALL, AND WHY IT IS LOAD-BEARING
    -------------------------------------------------
    It looks like a convenience for collapsing several public ports onto one
    listener. It is not. The home node runs firewalld, whose nft chain hooks
    input at `priority filter + 10` - AFTER iptables filter INPUT - and ends in
    `reject with icmpx admin-prohibited`. Only three things get past it:
    established/related, `iifname "lo"`, and `ct status dnat accept`. The public
    ports are NOT in firewalld's open list, so the ONLY reason inbound bond
    traffic is delivered at all is that REDIRECT is a DNAT and trips that third
    rule. Remove the redirect and the port goes dark while every iptables
    counter still says the packet arrived (infra#2134, epic #2112).

    Do not "simplify" this by opening the port in firewalld instead: its nft
    table carries the nftables owner flag, so even root gets `Operation not
    permitted`, and firewall-cmd times out on dbus on this node.

    A port mapped to itself gets no rule: redirecting a port to itself is a
    no-op at best and a self-loop at worst. In route mode that single skip is
    what leaves the wg ListenPort alone, with no special case for it.

    WHY THE WAN SCOPE IS CORRECTNESS, NOT TIDINESS
    ----------------------------------------------
    Whenever the transport is in play the rules MUST be scoped to the WAN
    interface. The transport delivers decoded datagrams to the real wg server
    on 127.0.0.1, and loopback traffic DOES traverse PREROUTING, so an unscoped
    rule covering the wg port would catch the transport's own output and
    redirect it straight back into the transport. That is an infinite loop, not
    a dropped packet.
    """
    scope = f"-i {wan_scope} " if wan_scope else ""
    lines = [
        "#!/bin/bash",
        "set -euo pipefail",
        "",
        "# Converge, do not accumulate. `-C || -A` is idempotent for an",
        "# IDENTICAL rule, but says nothing about a rule for the same port with",
        "# a DIFFERENT target. Changing the target used to leave the old rule in",
        "# place, and because iptables matches in order and the old rule sits",
        "# earlier, the old target kept winning: the new listener bound",
        "# successfully and received nothing. Seen live on the 51902 51900 ->",
        "# 51931 switch (infra#2112). So every rule for a managed port is purged",
        "# first, making this script declarative about the ports it owns.",
        "purge_port() {",
        "  local p=$1 n",
        "  while :; do",
        "    n=$(iptables -t nat -L PREROUTING --line-numbers -n 2>/dev/null \\",
        "        | awk -v pat=\"dpt:$p \" '/REDIRECT/ && $0 ~ pat {print $1; exit}')",
        '    [ -z "$n" ] && break',
        '    iptables -t nat -D PREROUTING "$n"',
        "  done",
        "}",
        "",
    ]
    # Sorted so the generated script is byte-stable across runs; an unstable
    # script would look like a config change on every restart.
    for public in sorted(mapping):
        local = mapping[public]
        # A port mapped to itself still gets purged: if it previously pointed
        # somewhere else, that stale rule must go even though we add nothing.
        lines.append(f"purge_port {public}")
        if public == local:
            continue
        lines.append(
            f"iptables -t nat -A PREROUTING {scope}-p udp --dport {public} -j REDIRECT --to-ports {local}"
        )
    path = sd / "redirect-ports.sh"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(path, 0o700)
    return path


def _sync_transport_env(
    sd: Path, *, transport_port: int | None, wg_server_port: int
) -> Path | None:
    """Write or remove the systemd EnvironmentFile for zippie-home-transport.

    zippie-home-transport.service uses ConditionPathExists on this file so
    route-mode hosts (where transport_port is unset) skip the daemon cleanly.
    """
    env_path = sd / TRANSPORT_ENV_FILENAME
    if not transport_port:
        env_path.unlink(missing_ok=True)
        return None
    body = (
        f"ZIPPIE_TRANSPORT_PORT={transport_port}\n"
        f"ZIPPIE_WG_SERVER_PORT={wg_server_port}\n"
    )
    sd.mkdir(parents=True, exist_ok=True)
    tmp = env_path.with_name(env_path.name + ".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(body)
    os.chmod(tmp, 0o600)
    os.replace(str(tmp), str(env_path))
    return env_path


# Everything the interface stanza is rendered from. Absent or empty means the
# conf CANNOT be rendered, and a half-rendered conf is not a degraded tunnel,
# it is no tunnel: `wan_iface` is in here because guessing it at `up` time
# would silently MASQUERADE out a different interface than the one the running
# tunnel was brought up with.
_CONF_INPUTS = ("private_key", "server_address", "ports", "wan_iface")

# A peer section starts at whichever of these appears first. `_append_peer`
# writes the comment above the header, and the comment is the only record of
# which client a peer belongs to, so the split has to keep it with the peer.
_PEER_MARKERS = ("[Peer]", "# client:")


def _conf_inputs_missing(meta: dict[str, Any]) -> list[str]:
    return [k for k in _CONF_INPUTS if not meta.get(k)]


def _render_interface(meta: dict[str, Any]) -> str:
    """Render the [Interface] stanza for pb-home0 from server.json.

    The single template, called by BOTH init and up. If these ever diverge the
    conf churns on every start, which reads as a config change on every restart
    and hides a real one.

    The ip_forward PostUp carries `|| true` on purpose: wg-quick ABORTS the
    entire bring-up when a PostUp fails, and that one legitimately cannot
    succeed everywhere. In an unprivileged hostNetwork container /proc/sys is
    read-only, so it dies with
        sysctl: error setting key 'net.ipv4.ip_forward': Read-only file system
    On a k8s node the value is ALREADY 1 (pod networking requires it -
    verified on the home-exit node), so the write is redundant
    there; on a bare host install it still succeeds. Tolerating the failure
    covers both without escalating the pod to privileged just to set a bit
    that is already set.
    """
    ports = [int(p) for p in meta["ports"]]
    wan = meta["wan_iface"]
    return f"""[Interface]
PrivateKey = {meta["private_key"]}
Address = {meta["server_address"]}
ListenPort = {ports[0]}
SaveConfig = false

PostUp = sysctl -w net.ipv4.ip_forward=1 || true
PostUp = iptables -A FORWARD -i %i -j ACCEPT; iptables -A FORWARD -o %i -j ACCEPT
PostUp = iptables -t nat -A POSTROUTING -o {wan} -j MASQUERADE
PostDown = iptables -D FORWARD -i %i -j ACCEPT; iptables -D FORWARD -o %i -j ACCEPT
PostDown = iptables -t nat -D POSTROUTING -o {wan} -j MASQUERADE
"""


def _peer_section(text: str) -> str:
    """Everything from the first peer marker on, verbatim."""
    lines = text.splitlines(keepends=True)
    for i, line in enumerate(lines):
        if line.lstrip().startswith(_PEER_MARKERS):
            return "".join(lines[i:])
    return ""


def _server_conf(
    wg_path: Path, meta: dict[str, Any], *, keep_peers: bool
) -> tuple[str, str]:
    """pb-home0.conf as it is on disk, and as server.json wants it."""
    old = wg_path.read_text(encoding="utf-8") if wg_path.is_file() else ""
    new = _render_interface(meta)
    peers = _peer_section(old) if keep_peers else ""
    if peers:
        new = new.rstrip("\n") + "\n\n" + peers
    return old, new


def _write_server_conf(
    wg_path: Path, meta: dict[str, Any], *, keep_peers: bool
) -> bool:
    """Write pb-home0.conf and report whether the bytes changed.

    The interface stanza is DERIVED from server.json and is therefore
    disposable; hand edits to it are discarded, which is the point - it means a
    template change can reach an initialised install without `init --force`,
    and `--force` REKEYS (infra#2048).

    keep_peers decides what happens to the [Peer] blocks, and the two callers
    genuinely differ:

      up    keep_peers=True. The peers are the provisioned clients and dropping
            one takes the live bond down. They are carried over VERBATIM rather
            than re-rendered from meta["clients"], so a peer added by live
            surgery (the travel router's ethernet path, 2026-07-30) survives a refresh even
            though it may not be in meta.
      init  keep_peers=False. init only reaches here on a NEW install or under
            --force, and --force is a rekey that resets meta["clients"] to {}.
            Carrying the old peers there would leave the conf advertising peers
            the new server key can never talk to.

    Written via a temp file and os.replace so a crash mid-write cannot leave a
    truncated conf on the PVC of a live exit. The temp name deliberately does
    not end in .conf - wg-quick treats every *.conf in /etc/wireguard as an
    interface.
    """
    old, new = _server_conf(wg_path, meta, keep_peers=keep_peers)
    if new == old:
        return False

    wg_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = wg_path.with_name(wg_path.name + ".tmp")
    # It holds the server private key, so it is never briefly world-readable.
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(new)
    os.chmod(tmp, 0o600)
    os.replace(str(tmp), str(wg_path))
    return True


def cmd_init(args: argparse.Namespace) -> int:
    ensure_root()
    sd = state_dir()
    sd.mkdir(parents=True, exist_ok=True)
    os.chmod(sd, 0o700)

    meta_path = sd / "server.json"
    if meta_path.exists() and not args.force:
        print(f"already initialized: {meta_path} (use --force to rekey)")
        # REDACTED. This used to dump server.json verbatim - including
        # private_key - to stdout. Harmless on a laptop, a real leak the moment
        # this runs as a container: `init` executes on EVERY pod start, so the
        # server's private key was reprinted into the pod log (and from there
        # into Datadog) on every restart and crashloop. Caught live 2026-07-27
        # on the first deploy; that key was rotated. cmd_show() already
        # redacted the same field - init simply never did.
        safe = json.loads(meta_path.read_text(encoding="utf-8"))
        safe.pop("private_key", None)
        print(json.dumps(safe, indent=2))
        return 0

    endpoint = args.public_endpoint or ""
    if args.require_real_endpoint and (not endpoint or _is_reserved_value(endpoint)):
        # The pod passes --require-real-endpoint: a first start must not
        # write a placeholder into server.json, where reconcile would then
        # keep it as the stored value (#390).
        print(
            f"init: refusing endpoint {endpoint!r}: it is empty or reserved for "
            "documentation; set a real one in Secret zippie-home-endpoint (key endpoint)",
            file=sys.stderr,
        )
        return 2

    priv, pub = gen_keypair()
    ports = [int(p) for p in args.ports.split(",")]
    wan = args.wan_iface or detect_wan_iface()
    network = args.network
    server_ip = args.server_address

    meta = {
        "endpoint": args.public_endpoint,
        "ports": ports,
        "public_key": pub,
        "private_key": priv,
        "network": network,
        "server_address": server_ip,
        "wan_iface": wan,
        # None = route mode (wg owns the public ports). An int means packet
        # mode: the userspace transport listens here and every public port is
        # redirected to it. cmd_up regenerates the rules from this value, so
        # flipping datapath is a meta edit + restart, not a rekey.
        "transport_port": args.transport_port,
        # Which public ports the transport claims. None + transport_port set
        # means ALL of them (full packet mode). A subset is the staged rollout:
        # give the transport a spare port and leave route mode carrying real
        # traffic on its own, so the receive path can be proven without a flag
        # day.
        "transport_public_ports": (
            [int(p) for p in args.transport_public_ports.split(",")]
            if args.transport_public_ports
            else None
        ),
        "next_host_octet": 2,
        "clients": {},
    }
    save_json(meta_path, meta)

    # keep_peers=False: a fresh install has no peers, and --force is a rekey
    # that has just reset meta["clients"] to {}.
    wg_path = wg_dir() / "pb-home0.conf"
    _write_server_conf(wg_path, meta, keep_peers=False)

    _write_redirect_script(sd, _redirect_mapping(ports, wg_port=ports[0]))

    print("Zippie home initialized")
    print(f"  public endpoint : {args.public_endpoint}")
    print(f"  public key      : {pub}")
    print(f"  listen ports    : {ports}")
    print(f"  WAN iface       : {wan}")
    print(f"  wg config       : {wg_path}")
    print(f"  state           : {meta_path}")
    print()
    print("Next:")
    print(f"  1) Port-forward UDP {ports} from your home gateway to this host")
    print("  2) sudo zippie-home up")
    print("  3) sudo zippie-home add-client travel-pi")
    return 0


def _load_meta() -> tuple[Path, dict[str, Any]]:
    sd = state_dir()
    meta_path = sd / "server.json"
    if not meta_path.is_file():
        sys.exit("not initialized; run: zippie-home init --public-endpoint HOST")
    return meta_path, load_json(meta_path, {})


def _append_peer(wg_path: Path, name: str, public_key: str, allowed: str) -> None:
    peer_block = f"""
# client:{name}
[Peer]
PublicKey = {public_key}
AllowedIPs = {allowed}
"""
    if wg_path.is_file():
        text = wg_path.read_text(encoding="utf-8")
        if public_key not in text:
            wg_path.write_text(text.rstrip() + "\n" + peer_block, encoding="utf-8")
    if which("wg") and Path("/sys/class/net/pb-home0").exists():
        run(
            ["wg", "set", "pb-home0", "peer", public_key, "allowed-ips", allowed],
            check=False,
        )


def _resolve_client_paths(paths_arg: str | None, profile: str | None) -> list[str]:
    if profile:
        return list(CLIENT_PROFILES[profile])
    if paths_arg:
        return [p.strip() for p in paths_arg.split(",") if p.strip()]
    return list(DEFAULT_PATH_NAMES[:3])


def cmd_add_client(args: argparse.Namespace) -> int:
    ensure_root()
    meta_path, meta = _load_meta()
    name = args.name
    if name in meta.get("clients", {}) and not args.force:
        sys.exit(f"client {name} exists (use --force)")

    path_names = _resolve_client_paths(args.paths, args.profile)
    ports = list(meta["ports"])
    prefix = _network_prefix(meta["network"])
    octet = int(meta.get("next_host_octet", 2))

    paths_out: list[dict[str, Any]] = []
    peers_meta: list[dict[str, Any]] = []

    for i, pname in enumerate(path_names):
        cpriv, cpub = gen_keypair()
        client_ip = f"{prefix}.{octet}"
        client_cidr = f"{client_ip}/32"
        port = ports[i % len(ports)]
        paths_out.append(
            {
                "name": pname,
                "private_key": cpriv,
                "public_key": cpub,
                "address_cidr": client_cidr,
                "port": port,
                "weight": 100 if i == 0 else 80,
                "priority": (i + 1) * 10,
                "match": _default_match(pname),
            }
        )
        peers_meta.append(
            {
                "name": pname,
                "public_key": cpub,
                "address": client_cidr,
                "port": port,
            }
        )
        _append_peer(wg_dir() / "pb-home0.conf", f"{name}/{pname}", cpub, client_cidr)
        octet += 1

    meta.setdefault("clients", {})[name] = {"paths": peers_meta}
    meta["next_host_octet"] = octet
    save_json(meta_path, meta)

    endpoint_host = str(meta["endpoint"]).split(":")[0]
    bundle = {
        "home": {
            "endpoint": endpoint_host,
            "ports": ports,
            "server_public_key": meta["public_key"],
        },
        "client": {
            "name": name,
            "paths": paths_out,
        },
        "config": {
            "home": {
                "endpoint": endpoint_host,
                "ports": ports,
                "server_public_key": meta["public_key"],
            },
            "policy": {"mode": "aggregate"},
            "paths": [
                {
                    "name": p["name"],
                    "weight": p["weight"],
                    "priority": p["priority"],
                    "match": p["match"],
                    "address_cidr": p["address_cidr"],
                    "private_key": p["private_key"],
                    "public_key": p["public_key"],
                    "port": p["port"],
                }
                for p in paths_out
            ],
        },
    }

    out_dir = state_dir() / "clients"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{name}.client.json"
    save_json(out_path, bundle)
    print(json.dumps(bundle, indent=2))
    print(f"\nsaved: {out_path}", file=sys.stderr)
    print(
        "copy this file to the travel device and run: sudo zippie import <file>",
        file=sys.stderr,
    )
    return 0


def _peer_blocks(text: str) -> list[tuple[int, int, str | None, str | None]]:
    """Each [Peer] block as (first line, end line, PublicKey, client name).

    A block runs from its `# client:<name>/<path>` comment (when it has one) or
    its `[Peer]` line to the line before the next block. The client name is
    None for a block with no comment, such as a peer added by hand.
    """
    lines = text.splitlines(keepends=True)
    starts = [i for i, line in enumerate(lines) if line.lstrip().startswith("[Peer]")]
    blocks = []
    for n, start in enumerate(starts):
        end = starts[n + 1] if n + 1 < len(starts) else len(lines)
        if n + 1 < len(starts) and lines[end - 1].lstrip().startswith("# client:"):
            end -= 1
        head, name = start, None
        if start > 0 and lines[start - 1].lstrip().startswith("# client:"):
            head = start - 1
            name = lines[head].strip().removeprefix("# client:").split("/", 1)[0]
        key = None
        for line in lines[start:end]:
            field, _, value = line.partition("=")
            if field.strip() == "PublicKey":
                key = value.strip()
        blocks.append((head, end, key, name))
    return blocks


def _drop_peers(text: str, public_keys: set[str]) -> tuple[str, int]:
    """Remove every [Peer] block whose PublicKey is in public_keys."""
    lines = text.splitlines(keepends=True)
    drop: set[int] = set()
    dropped = 0
    for head, end, key, _ in _peer_blocks(text):
        if key in public_keys:
            dropped += 1
            drop.update(range(head, end))
    out = "".join(line for i, line in enumerate(lines) if i not in drop)
    return out.rstrip("\n") + "\n", dropped


def _iface_up() -> bool:
    return Path("/sys/class/net/pb-home0").exists()


def _live_peers() -> set[str]:
    out = run(["wg", "show", "pb-home0", "peers"], check=True).stdout
    return {line.strip() for line in out.splitlines() if line.strip()}


def _keys_to_revoke(
    clients: dict[str, Any], names: list[str], conf_text: str
) -> set[str]:
    """server.json's path keys for the names, plus every key the conf files under them.

    `add-client --force` overwrites the server.json entry while leaving the
    earlier peers in the conf, so the conf's `# client:<name>/` comments are the
    only record of those keys.
    """
    keys = {p["public_key"] for n in names for p in clients[n]["paths"]}
    keys |= {k for _, _, k, name in _peer_blocks(conf_text) if name in names and k}
    return keys


def _write_conf_atomically(wg_path: Path, text: str) -> None:
    tmp = wg_path.with_name(wg_path.name + ".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, wg_path)


def _remove_live_peers(keys: set[str]) -> None:
    """Remove the keys from the running pb-home0 and read the peer list back."""
    for key in sorted(keys):
        run(["wg", "set", "pb-home0", "peer", key, "remove"], check=True)
    still = keys & _live_peers()
    if still:
        sys.exit(f"{len(still)} revoked peer(s) are still on the running pb-home0")


def _forget_clients(meta_path: Path, meta: dict[str, Any], names: list[str]) -> None:
    for n in names:
        del meta["clients"][n]
        bundle = state_dir() / "clients" / f"{n}.client.json"
        if bundle.is_file():
            bundle.unlink()
    save_json(meta_path, meta)


def cmd_revoke_client(args: argparse.Namespace) -> int:
    """Revoke clients: their peers stop being accepted, now and after a restart.

    The keys revoked are every path key server.json lists for each name AND
    every key in pb-home0.conf under a `# client:<name>/` comment. Each is
    removed from pb-home0.conf and from the running interface, which is then
    read back; only then does the client leave server.json and its saved bundle
    get deleted. Keys are never printed. A revoked device can only come back
    through a new add-client.
    """
    ensure_root()
    meta_path, meta = _load_meta()
    clients = meta.get("clients", {})
    unknown = [n for n in args.names if n not in clients]
    if unknown:
        sys.exit(f"no such client: {', '.join(unknown)}. Nothing has been changed.")
    live = _iface_up()
    if live and not which("wg"):
        sys.exit(
            "pb-home0 is up but `wg` is missing, so the running peers cannot be "
            "removed. Nothing has been changed."
        )

    wg_path = wg_dir() / "pb-home0.conf"
    text = wg_path.read_text(encoding="utf-8") if wg_path.is_file() else ""
    keys = _keys_to_revoke(clients, args.names, text)
    new_text, dropped = _drop_peers(text, keys)
    if wg_path.is_file():
        _write_conf_atomically(wg_path, new_text)
    if live:
        _remove_live_peers(keys)
    _forget_clients(meta_path, meta, args.names)

    if wg_path.is_file() and _drop_peers(wg_path.read_text(encoding="utf-8"), keys)[1]:
        sys.exit(f"revoked peer(s) are still in {wg_path}")
    print(
        f"revoked {', '.join(args.names)}: {len(keys)} key(s), "
        f"{dropped} peer block(s) removed from {wg_path.name}, "
        f"running interface {'checked clean' if live else 'not up'}; "
        f"{len(meta['clients'])} client(s) remain"
    )
    return 0


def cmd_add_path(args: argparse.Namespace) -> int:
    """Mint ONE new path (WG peer) for an EXISTING client.

    Exists because the alternative was live surgery: adding the ethernet path
    to the travel router (2026-07-30) meant hand-editing pb-home0.conf and server.json in
    the zippie-home PVC and running `wg set` by hand. add-client cannot do
    it - it always mints a whole new client with a fresh set of paths.
    """
    ensure_root()
    meta_path, meta = _load_meta()
    client = meta.get("clients", {}).get(args.client)
    if client is None:
        sys.exit(
            f"unknown client {args.client!r}; existing: {sorted(meta.get('clients', {}))}"
        )
    if any(pth["name"] == args.path for pth in client["paths"]):
        sys.exit(f"client {args.client!r} already has a path named {args.path!r}")

    cpriv, cpub = gen_keypair()
    prefix = _network_prefix(meta["network"])
    octet = int(meta.get("next_host_octet", 2))
    client_cidr = f"{prefix}.{octet}/32"
    ports = list(meta["ports"])
    # Rotation mirrors add-client, but real gateways often forward only ONE of
    # the advertised ports (the travel router forwards 51901 alone; a path handed 51900
    # sends into a black hole forever) - hence --port to pin it.
    port = args.port if args.port else ports[len(client["paths"]) % len(ports)]

    _append_peer(
        wg_dir() / "pb-home0.conf", f"{args.client}/{args.path}", cpub, client_cidr
    )
    client["paths"].append(
        {"name": args.path, "public_key": cpub, "address": client_cidr, "port": port}
    )
    meta["next_host_octet"] = octet + 1
    save_json(meta_path, meta)

    fragment = {
        "client": args.client,
        "path": {
            "name": args.path,
            "private_key": cpriv,
            "public_key": cpub,
            "address_cidr": client_cidr,
            "port": port,
            "match": _default_match(args.path),
        },
    }
    print(json.dumps(fragment, indent=2))
    print(
        f"\npeer appended to {wg_dir() / 'pb-home0.conf'}"
        " (and applied live if pb-home0 is up)",
        file=sys.stderr,
    )
    print(
        "on the device: merge path into /etc/zippie/keys.json"
        " (private_key/address_cidr/port under paths.<name>) and add a"
        " matching [[paths]] entry to zippie.toml",
        file=sys.stderr,
    )
    return 0


def _default_match(name: str) -> dict[str, Any]:
    mapping = {
        "starlink": {"type": "ssid", "ssid": "STARLINK"},
        "tmobile": {"type": "ssid", "ssid": "PHONE-TMO"},
        "verizon": {"type": "ssid", "ssid": "PHONE-VZ"},
        "ethernet": {"type": "interface", "interface": "eth0"},
        "hotspot": {"type": "interface", "interface": "apclix0"},
        "hotspot-2ghz": {"type": "interface", "interface": "apcli0"},
        "spare": {"type": "any"},
    }
    return mapping.get(name, {"type": "any"})


# The bond is an internet exit. Everything else it could reach from here (this
# host, the home network, the tailnet, the cluster) is refused.
_PRIVATE_CHAIN = "ZIPPIE-PRIVATE"
_PRIVATE_HOOK = ["PREROUTING", "-i", "pb-home0", "-j", _PRIVATE_CHAIN]
_TAILNET_DIRECT_PORT = 41641
_NOT_INTERNET = (
    "0.0.0.0/8",
    "10.0.0.0/8",  # leak-guard-allow: a standard range, no real address
    "100.64.0.0/10",  # leak-guard-allow: a standard range, no real address
    "127.0.0.0/8",
    "169.254.0.0/16",
    "172.16.0.0/12",  # leak-guard-allow: a standard range, no real address
    "192.168.0.0/16",  # leak-guard-allow: a standard range, no real address
    "224.0.0.0/3",
)


def _private_rules(server_address: str) -> dict[str, str]:
    """iptables-restore input per tool.

    mangle PREROUTING and not filter: it runs before any DNAT, so one chain
    covers this host, forwarded traffic and cluster service addresses, and no
    ACCEPT that another tool puts first in filter INPUT or FORWARD skips it.
    """
    server = server_address.split("/")[0]
    v4 = [
        "-m conntrack --ctstate ESTABLISHED --ctdir REPLY -j RETURN",
        # The travel router proves each path by pinging the server's bond address.
        f"-d {server}/32 -p icmp --icmp-type echo-request -j RETURN",
        # The tailnet client's direct path, open by port alone to any address.
        # Who may talk is up to the tailnet client that listens there. Without
        # it those devices fall back to a slower relay.
        f"-p udp --dport {_TAILNET_DIRECT_PORT} -j RETURN",
        "-m addrtype --dst-type LOCAL -j DROP",
        *(f"-d {net} -j DROP" for net in _NOT_INTERNET),
    ]
    # The bond carries no IPv6.
    chains = {"iptables": v4, "ip6tables": ["-j DROP"]}
    return {
        tool: f"*mangle\n:{_PRIVATE_CHAIN} - [0:0]\n"
        + "".join(f"-A {_PRIVATE_CHAIN} {rule}\n" for rule in rules)
        + "COMMIT\n"
        for tool, rules in chains.items()
    }


def _packet_filters() -> list[str]:
    ipv6 = Path("/proc/net/if_inet6").exists()
    return ["iptables", "ip6tables"] if ipv6 else ["iptables"]


def _refuse_private(server_address: str) -> None:
    """Install the IPv4 chain, or keep pb-home0 down and exit.

    Runs on every `up`, before the interface exists, and also when it is already
    up. The restore swaps the whole chain in one step.
    """
    rules = _private_rules(server_address)
    for tool in _packet_filters():
        done = run(
            [f"{tool}-restore", "--noflush"], check=False, input_text=rules[tool]
        )
        if done.returncode == 0:
            done = run([tool, "-t", "mangle", "-C", *_PRIVATE_HOOK], check=False)
            if done.returncode != 0:
                done = run([tool, "-t", "mangle", "-I", *_PRIVATE_HOOK], check=False)
        if done.returncode != 0 and tool == "ip6tables":
            # Every peer is listed with one IPv4 address, so no IPv6 can arrive
            # from the bond. Losing this second lock must not cost the bond.
            print(
                "private networks: no IPv6 refusal, ip6tables failed", file=sys.stderr
            )
        elif done.returncode != 0:
            # An interface left up by an earlier pod must not stay up unguarded.
            run(["wg-quick", "down", str(wg_dir() / "pb-home0.conf")], check=False)
            sys.exit(f"private networks: {tool} failed, pb-home0 is kept down")
    print("private networks: refused from the bond")


# The answers to a device that goes first inside the bond. The travel router marks
# that device's packets ECT(1), the only bits WireGuard copies to the outside. The
# mark stays with the connection and goes onto every answer, where the transport
# reads it. Nobody else's ECT(1) passes, in either direction.
_FIRST_CHAIN = "ZIPPIE-FIRST"
_FIRST_HOOKS = [
    ["FORWARD", way, "pb-home0", "-j", _FIRST_CHAIN] for way in ("-i", "-o")
]
_FIRST_RULES = f"""*mangle
:{_FIRST_CHAIN} - [0:0]
-A {_FIRST_CHAIN} -i pb-home0 -m tos --tos 0x01/0x03 -j CONNMARK --set-xmark 0x2000/0x2000
-A {_FIRST_CHAIN} -m tos --tos 0x01/0x03 -j TOS --set-tos 0x00/0x03
-A {_FIRST_CHAIN} -o pb-home0 -m connmark --mark 0x2000/0x2000 -j TOS --set-tos 0x01/0x03
COMMIT
"""


def _mark_first() -> None:
    """Without these rules every answer is treated alike, which is no reason to stop."""
    done = run(["iptables-restore", "--noflush"], check=False, input_text=_FIRST_RULES)
    for hook in _FIRST_HOOKS:
        if done.returncode != 0:
            break
        done = run(["iptables", "-t", "mangle", "-C", *hook], check=False)
        if done.returncode != 0:
            done = run(["iptables", "-t", "mangle", "-I", *hook], check=False)
    if done.returncode != 0:
        print("first devices: iptables failed, no answer goes first", file=sys.stderr)


def _drop_first_chain() -> None:
    for hook in _FIRST_HOOKS:
        run(["iptables", "-t", "mangle", "-D", *hook], check=False)
    run(["iptables", "-t", "mangle", "-F", _FIRST_CHAIN], check=False)
    run(["iptables", "-t", "mangle", "-X", _FIRST_CHAIN], check=False)


def _drop_chains() -> None:
    """Take the chains away again, so going back to an older script leaves nothing.

    Only once pb-home0 is gone: while it is up, they stay.
    """
    if _iface_up():
        print("pb-home0 is still up, keeping its private refusal", file=sys.stderr)
        return
    for tool in _packet_filters():
        run([tool, "-t", "mangle", "-D", *_PRIVATE_HOOK], check=False)
        run([tool, "-t", "mangle", "-F", _PRIVATE_CHAIN], check=False)
        run([tool, "-t", "mangle", "-X", _PRIVATE_CHAIN], check=False)
    _drop_first_chain()


def cmd_up(args: argparse.Namespace) -> int:
    ensure_root()
    meta_path, meta = _load_meta()
    conf = wg_dir() / "pb-home0.conf"
    if not conf.is_file():
        sys.exit(f"missing {conf}; run init")

    # Read once and reuse: the interface lives in the HOST netns (hostNetwork),
    # so it outlives a pod that died without running its SIGTERM teardown, and
    # both the conf refresh and the bring-up below have to agree about that.
    already_up = Path("/sys/class/net/pb-home0").exists()

    # BEFORE the conf re-render, not after: the re-render derives the conf from
    # server.json, so reconciling first is what makes a ConfigMap edit reach the
    # wire in one restart instead of two (#36).
    _apply_env_config(meta_path, meta)

    # Re-render the interface stanza from server.json on EVERY up (infra#2048).
    # init writes the conf once and returns early forever after, so before this
    # a changed ListenPort, PostUp or MASQUERADE interface reached an
    # initialised install only via `init --force` - which REKEYS the server and
    # invalidates every provisioned client bundle. That is re-provisioning every
    # travel device to change a port number. server.json is the source of truth
    # and its keys are read, never regenerated; the conf is derived state.
    missing = _conf_inputs_missing(meta)
    if already_up and args.bounce_if_changed and not missing:
        # The pod leaves the interface up when it stops (#802), so its next start is
        # the one moment at which changed settings can still reach the interface.
        # Down BEFORE the write: the old conf holds the rules that have to go.
        on_disk, wanted = _server_conf(conf, meta, keep_peers=True)
        if on_disk != wanted:
            print("wg conf: changed, taking pb-home0 down to apply it")
            run(["wg-quick", "down", str(conf)], check=False)
            already_up = _iface_up()
    if missing:
        # Leave a working conf alone rather than write a broken one over it.
        print(
            f"wg conf: NOT refreshed - {meta_path} is missing {missing}",
            file=sys.stderr,
        )
    elif _write_server_conf(conf, meta, keep_peers=True):
        print(f"wg conf: refreshed from {meta_path}")
        if already_up:
            # Deliberately NOT a bounce. Reconfiguring by tearing the interface
            # down would drop every live tunnel each time config changed, which
            # is a worse cure than the disease this fix exists for.
            print(
                "wg conf: pb-home0 is already up - new config applies at the next bring-up"
            )
    else:
        print("wg conf: unchanged")

    # Regenerate rather than trusting whatever init left on disk. init returns
    # early when already initialized, so a state dir provisioned before this
    # field existed - or edited to flip datapath - would otherwise keep running
    # stale rules forever. Writing from meta on every up makes the rules a pure
    # function of config, and the script itself is idempotent.
    ports = [int(p) for p in meta["ports"]]
    # Environment wins over meta. The state dir is a PVC written once by the
    # first init, and init refuses to rewrite it without --force (which
    # rekeys). So on k8s the ONLY way to change datapath without destroying
    # every provisioned client is to drive it from the ConfigMap. meta stays
    # the fallback for bare-host installs, where init is how you configure.
    tport = os.environ.get("ZIPPIE_TRANSPORT_PORT") or meta.get("transport_port")
    tport_int = int(tport) if tport else None
    tpublic_raw = os.environ.get("ZIPPIE_TRANSPORT_PUBLIC_PORTS")
    tpublic = (
        [p.strip() for p in tpublic_raw.split(",") if p.strip()]
        if tpublic_raw
        else meta.get("transport_public_ports")
    )
    mapping = _redirect_mapping(
        ports,
        wg_port=ports[0],
        transport_port=tport_int,
        transport_public_ports=[int(p) for p in tpublic] if tpublic else None,
    )
    redirect = _write_redirect_script(
        state_dir(),
        mapping,
        wan_scope=meta.get("wan_iface") if tport_int else None,
    )
    _sync_transport_env(state_dir(), transport_port=tport_int, wg_server_port=ports[0])
    print(f"redirects: {mapping}")
    run(["bash", str(redirect)], check=False)
    _refuse_private(meta["server_address"])
    _mark_first()
    if already_up:
        print("pb-home0 already up")
    else:
        run(["wg-quick", "up", str(conf)])
        print("pb-home0 is up")
    print(f"endpoint {meta['endpoint']} ports {meta['ports']}")
    print("ensure gateway forwards these UDP ports to this host")
    return 0


def cmd_down(_: argparse.Namespace) -> int:
    ensure_root()
    conf = wg_dir() / "pb-home0.conf"
    run(["wg-quick", "down", str(conf)], check=False)
    _drop_chains()
    print("pb-home0 down")
    return 0


def cmd_show(_: argparse.Namespace) -> int:
    meta_path, meta = _load_meta()
    safe = dict(meta)
    safe.pop("private_key", None)
    print(json.dumps(safe, indent=2))
    if which("wg") and Path("/sys/class/net/pb-home0").exists():
        print("\n--- wg show pb-home0 ---")
        print(run(["wg", "show", "pb-home0"], check=False).stdout)
    print(f"\nstate: {meta_path}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="zippie-home", description="Zippie home exit server"
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    init = sub.add_parser("init", help="initialize home server keys + wg config")
    init.add_argument(
        "--public-endpoint",
        required=True,
        help="public DNS or IP clients use (e.g. home.example.com or x.x.x.x)",
    )
    init.add_argument("--ports", default="51820,51821,51822,51823")
    init.add_argument("--network", default="10.66.0.0/24")
    init.add_argument("--server-address", default="10.66.0.1/24")
    init.add_argument("--wan-iface", default=None)
    init.add_argument(
        "--require-real-endpoint",
        action="store_true",
        help="refuse an empty or reserved (documentation) endpoint when creating state",
    )
    init.add_argument(
        "--transport-port",
        type=int,
        default=None,
        help="packet mode: local port the userspace transport listens on. "
        "Every public port is redirected to it (firewalld only passes "
        "DNAT'd traffic). Omit for route mode.",
    )
    init.add_argument(
        "--transport-public-ports",
        default=None,
        help="comma-separated public ports the transport claims. Omit to "
        "claim all of them. A subset is the staged rollout: the transport "
        "gets a spare port while route mode keeps its own.",
    )
    init.add_argument("--force", action="store_true")
    init.set_defaults(func=cmd_init)

    add = sub.add_parser(
        "add-client", help="provision a travel client bundle (one WG peer per path)"
    )
    add.add_argument("name")
    path_group = add.add_mutually_exclusive_group()
    path_group.add_argument(
        "--paths",
        default=None,
        help="comma-separated path names (default: starlink,tmobile,verizon)",
    )
    path_group.add_argument(
        "--profile",
        choices=sorted(CLIENT_PROFILES),
        default=None,
        help="device path preset (e.g. gl-mt3000 -> ethernet,hotspot,hotspot-2ghz)",
    )
    add.add_argument("--force", action="store_true")
    add.set_defaults(func=cmd_add_client)

    addp = sub.add_parser(
        "add-path", help="mint one new path (WG peer) for an EXISTING client"
    )
    addp.add_argument("client")
    addp.add_argument("path")
    addp.add_argument(
        "--port",
        type=int,
        default=None,
        help="endpoint port for this path (default: rotate through server ports;"
        " pin to the one port your gateway actually forwards)",
    )
    addp.set_defaults(func=cmd_add_path)

    rev = sub.add_parser(
        "revoke-client",
        help="stop accepting a client's keys: drop its peers, its entry and its bundle",
    )
    rev.add_argument("names", nargs="+")
    rev.set_defaults(func=cmd_revoke_client)

    up = sub.add_parser("up", help="bring up WireGuard exit")
    up.add_argument(
        "--bounce-if-changed",
        action="store_true",
        help="restart a running interface when its settings differ from server.json",
    )
    up.set_defaults(func=cmd_up)
    down = sub.add_parser("down", help="tear down WireGuard exit")
    down.set_defaults(func=cmd_down)
    show = sub.add_parser("show", help="show server state")
    show.set_defaults(func=cmd_show)
    return p


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        rc = args.func(args)
    except subprocess.CalledProcessError as exc:
        print(exc.stderr or exc.stdout or str(exc), file=sys.stderr)
        rc = exc.returncode or 1
    sys.exit(rc)


if __name__ == "__main__":
    main()
