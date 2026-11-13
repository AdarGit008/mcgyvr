"""The rig agent's sessions: the containers a session runs and what the hub hears.

A session begins with ``session_prepare``, which checks that this rig lends the
role asked for, takes a tunnel port and, for a head, a loopback port for its API,
and starts a thread that runs the session's operations one at a time. That thread
prepares the tunnel container and reads the WireGuard key, address and gateway it
printed; ``tunnel_up`` then plans a path to every peer, and the thread walks each
peer's candidates and last its relay, pinging the peer's tunnel address to tell a
path that carries a full-size packet from one that does not, and reports the paths
and their round trips to the hub.

``worker_start`` starts one worker container per card asked for, opens the
tunnel's rules to those workers and waits for them to listen. ``head_start``
checks the model's digest, opens the tunnel to the head's rpc devices, starts the
head and follows its ``/health`` route, failing the load as stalled when the
tunnel stops sending the head's workers a mebibyte at a time, warming the head
with one chat completion, and then saying ready.

Once ready, the thread renews the tunnel's lease, checks that every container still
runs, and fails the session when a worker's tunnel traffic stops arriving. Ending a
session removes its containers, rests its tunnel port, frees the tensor cache, and
keeps its final state long enough for a late query to read it. Every fact about the
machine — the setup being lent, the cards, the interfaces, the tensor cache — is
handed in through ``Machine``, so the whole of this runs off a fake docker.
"""

from __future__ import annotations

import contextlib
import hashlib
import http.client
import ipaddress
import json
import os
import queue
import socket
import sys
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Protocol

from mcgyvr import hubwire, redact
from mcgyvr.rig import (
    commands,
    credentials,
    hardware,
    identity,
    inventory,
    pooled,
    protocol,
    sessionwire,
    tensorcache,
    tunnel,
    udpwire,
)
from mcgyvr.rig import sharing as sharing_module
from mcgyvr.rig.sessionwire import SessionCode
from mcgyvr.serving import llamacpp

#: The session state machine, which ``_move`` enforces: the states a session may enter.
TRANSITIONS: dict[str, frozenset[str]] = {
    "preparing": frozenset({"prepared", "failed", "stopped"}),
    "prepared": frozenset({"tunnel_up", "starting", "failed", "stopped"}),
    "tunnel_up": frozenset({"starting", "failed", "stopped"}),
    "starting": frozenset({"loading", "ready", "failed", "stopped"}),
    "loading": frozenset({"ready", "failed", "stopped"}),
    "ready": frozenset({"failed", "stopped"}),
    "failed": frozenset({"stopped"}),
    "stopped": frozenset(),
}
#: The states in which a session still holds its cards, ports and containers.
LIVE = frozenset(TRANSITIONS) - {"failed", "stopped"}
#: How many ended sessions stay in the table, so a late query still reads theirs.
ENDED_KEPT = 16
#: How many ids of the frames this agent sent are remembered, so a hub error
#: that names one can be traced back to the session the frame was about.
SAID_KEPT = 64
#: How many tail lines of a container's log are kept as the excerpt of a failure.
LOG_LINES = 60
#: How many bytes of a head's model file are hashed before the lease is renewed again.
DIGEST_CHUNK = 1 << 22
#: How long the head's ``/health`` request may take before the head counts as down.
HEALTH_TIMEOUT_S = 2.0
#: How many rounds teardown lists and removes the session's containers in.
TEARDOWN_ROUNDS = 3
#: The feature that says this rig advertises the units it shares, with their slots,
#: in ``unit_advert`` frames; a rig names it even when it lends no session.
HITCHHIKE_FEATURE = hubwire.FEATURE_HITCHHIKE_UNITS
#: The feature that says this rig walks STUN candidates and its peers' relays.
TRAVERSAL_FEATURE = hubwire.FEATURE_TRAVERSAL
#: The feature that says this rig runs one session per card, never two on one card.
#: A rig that names it may hold several sessions at once, one per card.
MULTI_SESSION_FEATURE = hubwire.FEATURE_MULTI_SESSION
#: The feature that says this rig forwards its tunnel ports on its home router when
#: the hub asks and answers the hub's check: named only when the owner allowed it
#: on this rig (``Sharing.port_forward``), as the hub asks only when they agreed
#: there too.
PORT_MAP_FEATURE = hubwire.FEATURE_PORT_MAP
#: The feature that says this rig takes a session's worker <-> worker ring peers
#: (:data:`mcgyvr.hubwire.FEATURE_RING_PEERS`): named only when the owner turned it
#: on (``Sharing.ring_links``) on a rig whose sessions run in containers, and kept
#: out of FEATURES, so a rig without the switch names what it always named.
RING_PEERS_FEATURE = hubwire.FEATURE_RING_PEERS
#: Every feature the hello and the offer name, within ``MAX_FEATURES``, no repeats,
#: each one of the wire's (:data:`mcgyvr.hubwire.FEATURES`, which the hub publishes):
#: ``probe`` and ``traversal``: it answers UDP probes and walks STUN candidates,
#: ``head_slots``: it reads the slots of the head it runs,
#: the hitchhike units and the several sessions a card rig holds,
#: and ``port_map``: it forwards its tunnel ports on its router when asked.
#: ``offer`` names only ``HITCHHIKE_FEATURE`` for a rig that lends nothing.
#: ``backend_select`` is not named: a worker starts the same whatever ``backend``
#: its card names (:attr:`mcgyvr.rig.sessionwire.WorkerCard.backend` is read and not
#: used yet), so the hub names only the backends every fork speaks.
FEATURES = (
    hubwire.FEATURE_PROBE,
    TRAVERSAL_FEATURE,
    hubwire.FEATURE_HEAD_SLOTS,
    HITCHHIKE_FEATURE,
    MULTI_SESSION_FEATURE,
    PORT_MAP_FEATURE,
)
#: The feature that says this rig offers the builds it can start and starts the
#: one a start names (:data:`mcgyvr.hubwire.FEATURE_RUNTIME_SELECT`): named only
#: when it offers a ring build (:func:`rig_builds`), and kept out of FEATURES,
#: so a rig without one names what it always named.
RUNTIME_SELECT_FEATURE = hubwire.FEATURE_RUNTIME_SELECT
#: The feature that says this rig heads sessions with no card for rigs that
#: dial in (:data:`mcgyvr.hubwire.FEATURE_HUB_HEAD`): named only when the
#: owner gave the consent (``Sharing.hub_head``) on a rig that offers a build
#: able to run it (:func:`takes_hub_head`), and kept out of FEATURES, so a rig
#: without both names what it always named. The frames of a session prepared
#: while it was named are read with the hub-head fields.
HUB_HEAD_FEATURE = hubwire.FEATURE_HUB_HEAD
#: The cores a hub head keeps for itself (sampling, the input rows, the
#: graph); its output worker computes on the rest of the cores lent, so a
#: hub head needs at least one more than this.
HUB_HEAD_CORES = 1
#: How many tail lines of a hub head's log are read for its wave line: every
#: line it printed before it answered ``/health``, at the fork's default
#: verbosity, with room to spare.
HUB_HEAD_LOG_LINES = 5000
#: The line a fork head prints at its default verbosity once its slots run in
#: waves (``tools/server/server-context.cpp``): this, the count it took, and
#: ``disjoint-slot waves``.
WAVES_ON = "wave dispatch enabled with "
#: The warning a fork head prints when its waves cannot overlap: a local
#: device waits for an rpc device's activations inside each decode.
WAVES_SERIAL = "wave dispatch: a local device takes its input from an RPC device"
#: The llama.cpp RPC protocol of the pinned build, as the wire names it: what
#: a rig running that build declares in its hello.
PINNED_RPC_PROTO = hubwire.RpcProto(
    major=llamacpp.RPC_PROTO_MAJOR, minor=llamacpp.RPC_PROTO_MINOR
)
#: What a native rig (a Mac or Windows rig lending with ``launcher: native``)
#: names: every feature but ``traversal``, until a reply to the helper's own
#: UDP is known to pass the host firewall unasked; until then the hub pairs it
#: with rigs on its own LAN alone, so it forwards no port either (``port_map``).
NATIVE_FEATURES = tuple(
    name for name in FEATURES if name not in (TRAVERSAL_FEATURE, PORT_MAP_FEATURE)
)
#: How many sessions a rig runs at once: one per tunnel port, each with its own.
#: The live session count and the tunnel port count are the same number.
MAX_LIVE_SESSIONS = sharing_module.TUNNEL_PORTS
#: How many attempts of time is kept back for a peer's relay by ``candidate_time``.
RELAY_ATTEMPTS = 2
#: How many free loopback ports are drawn for a head's API before a head is
#: refused: a port another session holds is drawn again, and a drawn port is
#: free now, since ``free_port`` binds and closes a kernel-chosen port.
API_PORT_TRIES = 8
#: The traversal timings: how long one STUN attempt waits for its answer, in ms,
#: how often the keepalive sends a packet to hold the NAT binding open, in seconds,
#: and how long that keepalive keeps sending before it stops, in seconds.
STUN_WAIT_MS = 500
KEEP_EVERY_S = 15
KEEP_FOR_S = 600
#: The warm-up request: this many words of filler, answered with this many tokens,
#: so the head loads its weights and its cache before the session says ready.
WARM_UP_WORDS = 600
WARM_UP_TOKENS = 32
#: The warm-up prompt is kept to this share of the head's context, less the tokens
#: asked for, so a warm-up never fills the head's window; a smaller one gets a word.
WARM_UP_CONTEXT_SHARE = 4
#: How many bytes the tunnel must send a head's workers within ``stall_s`` for the
#: load to count as moving: fewer fails it as ``load_stalled``, naming the bytes
#: sent, the time they took, and the longest stretch without moving; the tunnel's
#: own transfer counts decide, so a thinking head is told from a stopped one.
LOAD_STALL_BYTES = 1 << 20


class Docker(Protocol):
    """The container calls a session makes, by container name.

    A call that fails raises ``pooled.PoolError``, which the session's thread turns
    into a tunnel or start failure for the hub; ``try_script`` and ``renew_lease``
    report failure as ``False`` instead, so a poll can answer "not yet" without
    failing the session.
    """

    def ensure_tunnel_image(self) -> str: ...

    def start(self, argv: Sequence[str]) -> None: ...

    def run_script(self, name: str, script: str, *args: str) -> str: ...

    def try_script(self, name: str, script: str, *args: str) -> bool: ...

    def run_python(self, name: str, source: str, *args: str) -> str: ...

    def start_python(self, name: str, source: str, *args: str) -> None: ...

    def renew_lease(self, name: str) -> bool: ...

    def logs(self, name: str, tail: int) -> str: ...

    def state(self, name: str) -> str | None: ...

    def remove(self, names: Sequence[str]) -> None: ...

    def owned(self) -> list[pooled.Owned]: ...


class SessionHost(Protocol):
    """What a session asks of the machine its tunnel and engines run on.

    The session's own logic — states, the walk to each peer, the watch on a
    head's workers, the failures the hub is told — is the same whatever runs
    the parts; this seam is the machine. :class:`DockerHost` runs them in
    containers over a :class:`Docker` daemon, exactly as before the seam (a
    test pins its calls); :class:`mcgyvr.rig.userwg.NativeHost` runs them on a
    Mac or Windows host through the ``mcgyvr-wg`` helper. Parts are named by
    their container names (:func:`mcgyvr.rig.pooled.container_name`) on both.

    A step a session cannot continue without raises ``pooled.PoolError``;
    ``listening`` and ``renew_lease`` answer failure as ``False``, ``state`` as
    ``None``, and ``remove`` and ``logs`` never fail.
    """

    def tunnel_image(self) -> str: ...

    def start_tunnel(self, spec: pooled.TunnelSpec) -> None: ...

    def tunnel_hello(self, name: str) -> pooled.TunnelHello | None: ...

    def stun(
        self, name: str, port: int, token: str, servers: Sequence[tuple[str, int]]
    ) -> list[tuple[str, str, int]]: ...

    def keep(
        self, name: str, port: int, token: str, servers: Sequence[tuple[str, int]]
    ) -> None: ...

    def tunnel_up(self, name: str, plan: tunnel.TunnelPlan) -> None: ...

    def aim(self, name: str, port: int, aims: Sequence[Aim]) -> None: ...

    def peers(self, name: str, pokes: Sequence[str]) -> pooled.PeersSeen | None: ...

    def ping(self, name: str, host: str) -> pooled.PingSeen: ...

    def birthday(
        self,
        name: str,
        port: int,
        host: str,
        target: int,
        count: int,
        *,
        burst: bool,
    ) -> None: ...

    def transfer(
        self, name: str, pokes: Sequence[str]
    ) -> tuple[dict[str, int], dict[str, int]]: ...

    def head_runtime(self, share: sharing_module.Sharing) -> str | None: ...

    def head_bind(self, hello: pooled.TunnelHello) -> str: ...

    def head_key(self) -> str | None:
        """A new key for one session's head API, or None for a head that is
        reached by no other local process (a container's, on its own network)."""
        ...

    def local_device(self, number: int) -> str | None: ...

    def start_worker(self, spec: pooled.WorkerSpec) -> None: ...

    def open_worker(
        self, name: str, own: str, port: int, nets: Sequence[str]
    ) -> None: ...

    def listening(self, name: str, own: str, port: int) -> bool: ...

    def open_head(
        self, name: str, own: str, gateway: str, pairs: Sequence[str]
    ) -> None: ...

    def open_ring(self, name: str, own: str, pairs: Sequence[str]) -> None: ...

    def start_head(self, spec: pooled.HeadSpec) -> None: ...

    def start_output(self, spec: pooled.OutputSpec) -> None: ...

    def renew_lease(self, name: str) -> bool: ...

    def logs(self, name: str, tail: int) -> str: ...

    def state(self, name: str) -> str | None: ...

    def remove(self, names: Sequence[str]) -> None: ...

    def owned(self) -> list[pooled.Owned]: ...


@dataclass(frozen=True)
class Aim:
    """Where the tunnel points one peer: its key, the host and port aimed at
    (``None`` and 0 for no aim), whether the port must match too (``exact``),
    and whether WireGuard's endpoint moves to it (``moved``)."""

    key: str
    host: str | None
    port: int
    exact: bool
    moved: bool


class DockerHost:
    """The parts of a session as containers, over a :class:`Docker` daemon.

    Each method makes the docker calls the session made before the host seam,
    with the same arguments in the same order: the tunnel container and its
    scripts, the STUN probe and keep-alive run with the tunnel image's python,
    and the worker and head containers, run as ``owner``.
    """

    def __init__(self, docker: Docker, owner: pooled.Owner) -> None:
        self.docker = docker
        self._owner = owner

    def tunnel_image(self) -> str:
        return self.docker.ensure_tunnel_image()

    def start_tunnel(self, spec: pooled.TunnelSpec) -> None:
        self.docker.start(pooled.tunnel_argv(spec, self._owner))

    def tunnel_hello(self, name: str) -> pooled.TunnelHello | None:
        return pooled.read_tunnel_hello(self.docker.logs(name, LOG_LINES))

    def stun(
        self, name: str, port: int, token: str, servers: Sequence[tuple[str, int]]
    ) -> list[tuple[str, str, int]]:
        pairs = [word for host, at in servers for word in (host, str(at))]
        self.docker.run_script(name, pooled.STUN_SCRIPT, str(port), *pairs)
        said = self.docker.run_python(
            name,
            _udpwire_source(),
            "stun",
            str(port),
            token,
            str(udpwire.STUN_ATTEMPTS),
            str(STUN_WAIT_MS),
            *pairs,
        )
        rtts = []
        for line in said.splitlines():
            words = line.split()
            if len(words) == 4 and words[0] == "rtt" and words[3].isdigit():
                rtts.append((words[1], words[2], int(words[3])))
        return rtts

    def keep(
        self, name: str, port: int, token: str, servers: Sequence[tuple[str, int]]
    ) -> None:
        pairs = [word for host, at in servers for word in (host, str(at))]
        self.docker.start_python(
            name,
            _udpwire_source(),
            "keep",
            str(port),
            token,
            str(KEEP_EVERY_S),
            str(KEEP_FOR_S),
            pooled.KEEPER_PID_FILE,
            *pairs,
        )

    def tunnel_up(self, name: str, plan: tunnel.TunnelPlan) -> None:
        self.docker.run_script(name, pooled.TUNNEL_SCRIPT, *plan.script_args())

    def aim(self, name: str, port: int, aims: Sequence[Aim]) -> None:
        args = [str(port)]
        for one in aims:
            mode = "exact" if one.exact else "host"
            args += [
                one.key,
                one.host if one.host is not None else "-",
                str(one.port),
                mode,
                "1" if one.moved else "0",
            ]
        self.docker.run_script(name, pooled.PATH_SCRIPT, *args)

    def peers(self, name: str, pokes: Sequence[str]) -> pooled.PeersSeen | None:
        return pooled.read_peers(
            self.docker.run_script(name, pooled.PEERS_SCRIPT, *pokes)
        )

    def ping(self, name: str, host: str) -> pooled.PingSeen:
        return pooled.read_ping(self.docker.run_script(name, pooled.PING_SCRIPT, host))

    def birthday(
        self,
        name: str,
        port: int,
        host: str,
        target: int,
        count: int,
        *,
        burst: bool,
    ) -> None:
        """Run the birthday dance in the tunnel container: a bounded burst of
        probe packets (``burst``: one from each of ``count`` sockets at
        ``host:target``; else one socket probing ``count`` ports from
        ``target`` on ``host``)."""
        if burst:
            args = ["birthday", "burst", host, str(target), str(count)]
        else:
            args = ["birthday", "probe", str(port), host, str(target), str(count)]
        self.docker.run_python(name, _udpwire_source(), *args)

    def transfer(
        self, name: str, pokes: Sequence[str]
    ) -> tuple[dict[str, int], dict[str, int]]:
        said = self.docker.run_script(name, pooled.TRANSFER_SCRIPT, *pokes)
        return pooled.read_transfer(said), pooled.read_sent(said)

    def head_runtime(self, share: sharing_module.Sharing) -> str | None:
        return share.image

    def head_bind(self, hello: pooled.TunnelHello) -> str:
        return str(ipaddress.IPv4Interface(hello.address).ip)

    def head_key(self) -> str | None:
        return None

    def local_device(self, number: int) -> str | None:
        return f"CUDA{number}"

    def start_worker(self, spec: pooled.WorkerSpec) -> None:
        self.docker.start(pooled.worker_argv(spec, self._owner))

    def open_worker(self, name: str, own: str, port: int, nets: Sequence[str]) -> None:
        self.docker.run_script(name, pooled.OPEN_WORKER_SCRIPT, own, str(port), *nets)

    def listening(self, name: str, own: str, port: int) -> bool:
        return self.docker.try_script(name, pooled.LISTENING_SCRIPT, own, str(port))

    def open_head(
        self, name: str, own: str, gateway: str, pairs: Sequence[str]
    ) -> None:
        self.docker.run_script(name, pooled.OPEN_HEAD_SCRIPT, own, gateway, *pairs)

    def open_ring(self, name: str, own: str, pairs: Sequence[str]) -> None:
        self.docker.run_script(name, pooled.OPEN_RING_SCRIPT, own, *pairs)

    def start_head(self, spec: pooled.HeadSpec) -> None:
        self.docker.start(pooled.head_argv(spec, self._owner))

    def start_output(self, spec: pooled.OutputSpec) -> None:
        self.docker.start(pooled.output_argv(spec, self._owner))

    def renew_lease(self, name: str) -> bool:
        return self.docker.renew_lease(name)

    def logs(self, name: str, tail: int) -> str:
        return self.docker.logs(name, tail)

    def state(self, name: str) -> str | None:
        return self.docker.state(name)

    def remove(self, names: Sequence[str]) -> None:
        self.docker.remove(names)

    def owned(self) -> list[pooled.Owned]:
        return self.docker.owned()


@dataclass(frozen=True, kw_only=True)
class Timing:
    """Every wait a session makes, in seconds.

    ``tick_s`` is how long the session's thread waits for an operation before it
    ticks; ``lease_s`` and ``renew_s`` how long the tunnel's lease lasts and how
    often it is touched; ``monitor_s`` how often the containers and the peers are
    checked; ``prepare_s``, ``start_s`` and ``load_s`` how long the tunnel, the
    workers and the head may take; ``poll_s`` how long one step waits before looking
    again; ``grace_s`` how long the hub may be away before the sessions are stopped;
    ``stop_wait_s`` how long ``close`` waits for a session's thread and the cache
    check; ``peer_lost_s`` how long a worker may go unheard; ``stall_s`` how long a
    load may send nothing; ``warm_s`` how long the head's warm-up may run;
    ``attempt_s`` and ``connect_s`` how long one candidate and the whole walk may
    take; and ``port_rest_s`` how long a tunnel port rests before another session
    prefers a port that rested longer.
    """

    tick_s: float = 1.0
    lease_s: int = 60
    renew_s: float = 10.0
    monitor_s: float = 5.0
    prepare_s: float = 120.0
    start_s: float = 120.0
    load_s: float = 1800.0
    poll_s: float = 1.0
    grace_s: float = 30.0
    stop_wait_s: float = 120.0
    peer_lost_s: float = 45.0
    stall_s: float = 240.0
    warm_s: float = 300.0
    # The walk's budget: the default time one candidate is aimed at, and the whole walk.
    attempt_s: float = 6.0
    connect_s: float = 60.0
    # How long a tunnel port rests after its session before another session prefers
    # a port that rested longer; a shorter rest is taken when every free port was
    # used within this time, and the log then says how short that rest was.
    port_rest_s: float = 120.0


@dataclass(frozen=True, kw_only=True)
class Machine:
    """The machine a session runs on, handed in so sessions run off a fake host.

    ``sharing`` is what this rig lends now, ``report`` the cards it has,
    ``inventory`` the models it holds, ``interfaces`` the addresses the tunnel is
    advertised on, ``owner`` the user the containers run as, and ``cache_dir`` the
    tensor cache a head and its workers may mount. The rest is how a session reaches
    its own host: ``free_port`` for the head's API, ``head_health`` and ``warm_up``
    for the head's health and its warm-up (each given the head's key, or None), and
    ``bind_relay`` for this rig's side of a relay socket.
    """

    sharing: Callable[[], sharing_module.Sharing]
    report: Callable[[], hardware.Report]
    inventory: Callable[[], inventory.Inventory]
    interfaces: Callable[[], tuple[tuple[str, ipaddress.IPv4Interface], ...]]
    owner: pooled.Owner
    cache_dir: Path | None
    free_port: Callable[[], int]
    head_health: Callable[[int, str | None], str]
    warm_up: Callable[[int, int, str | None], bool]
    bind_relay: Callable[[sessionwire.RelayGrant], int | None]


class _FailureError(Exception):
    """A failure that ends a session with ``code`` on the wire.

    ``message`` is the one line the hub is told and ``excerpt`` the container log
    tail kept beside it; ``_fail`` joins the two into the state's log excerpt.
    """

    def __init__(self, code: str, message: str, excerpt: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.excerpt = excerpt


@dataclass(eq=False)
class _Session:
    id: str
    role: str
    sharing: sharing_module.Sharing
    listen_port: int
    api_port: int | None
    endpoints: tuple[sessionwire.Endpoint, ...]
    host: SessionHost  # what runs the session's parts: containers, or the helper
    # The settings the session was prepared under, which its frames are read
    # by (:meth:`Sessions._features_of`); never replaced, as ``sharing`` is
    # by a start. None reads by ``sharing``.
    prepared_by: sharing_module.Sharing | None = None
    state: str = "preparing"
    error_code: str | None = None
    log_excerpt: str = ""
    hello: pooled.TunnelHello | None = None
    pending: list[str] = field(default_factory=list)
    tunnel_asked: sessionwire.TunnelUp | None = None
    plan: tunnel.TunnelPlan | None = None
    workers_asked: sessionwire.WorkerStart | None = None
    workers: tuple[tuple[int, int, int], ...] = ()  # the card, its GPU number and port
    # The build its worker or head runs (:func:`rig_builds`), None for the one
    # a rig that offers no builds runs.
    build: RigBuild | None = None
    head_asked: sessionwire.HeadStart | None = None
    head: pooled.HeadSpec | None = None
    head_file: Path | None = None
    # A hub head's output worker (:meth:`Sessions._plan_hub_head`), started
    # before its head; None for every other head.
    output: pooled.OutputSpec | None = None
    rpc: tuple[tuple[str, int], ...] = ()
    containers: list[str] = field(default_factory=list)
    ops: queue.Queue[str] = field(default_factory=queue.Queue)
    outstanding: int = 0
    stopping: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None
    renewed_at: float = 0.0
    checked_at: float = 0.0
    watched_at: float = 0.0
    heard: dict[str, tuple[int, float]] = field(default_factory=dict)
    sent: int | None = None  # the bytes the tunnel sent the head's rpc peers
    moved: tuple[int, float] | None = None  # that count and when it was seen
    quiet_s: float = 0.0  # the longest the load went without moving, for the log
    traversal: sessionwire.Traversal | None = None
    stun_rtt_us: int | None = None
    report: tuple[sessionwire.PeerPath, ...] | None = None
    reported_to: list[str] = field(default_factory=list)
    released: bool = False  # whether teardown has run and the cards are free
    # The cache names the ledger vouched for when this session took the tensor
    # cache, or None while it holds none: what its workers stored is the rest.
    cache_before: frozenset[str] | None = None

    @property
    def tunnel_name(self) -> str:
        return pooled.container_name(self.id, "tunnel")

    @property
    def cards(self) -> frozenset[int]:
        """The card indexes this session holds.

        The cards its workers were asked for and the local cards its head was asked
        for; a card another rig lends for a peer of this session is not held here.
        """
        held: set[int] = set()
        if self.workers_asked is not None:
            held.update(card.card_index for card in self.workers_asked.cards)
        if self.head_asked is not None:
            held.update(
                device.card_index
                for device in self.head_asked.devices
                if isinstance(device, sessionwire.LocalDevice)
            )
        return frozenset(held)


def free_port() -> int:
    """A loopback port the kernel hands out free now, bound and closed again.

    The head's API is published on such a port, so only this host can reach it.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port: int = probe.getsockname()[1]
        return port


def head_health(port: int, key: str | None = None) -> str:
    """Ask the head's ``/health`` on a loopback port for its state.

    ``ok`` for a 200, ``loading`` for a 503, and ``down`` for any other answer, a
    refused connection, or a request that took longer than ``HEALTH_TIMEOUT_S``.
    The key is sent when there is one, though llama-server asks none of
    ``/health``, so the answer never hangs on that rule.
    """
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=HEALTH_TIMEOUT_S)
    try:
        connection.request("GET", "/health", headers=hubwire.bearer(key))
        status = connection.getresponse().status
    except (OSError, http.client.HTTPException):
        return "down"
    finally:
        connection.close()
    if status == http.HTTPStatus.OK:
        return "ok"
    return "loading" if status == http.HTTPStatus.SERVICE_UNAVAILABLE else "down"


def warm_up(
    port: int, ctx: int, key: str | None = None, timeout: float = Timing().warm_s
) -> bool:
    """Warm the head at this port with one chat completion of filler words.

    The prompt is ``WARM_UP_WORDS`` words or as many as fit in the head's context,
    and the answer is asked for without streaming, with the head's key when it has
    one; true when the head answered 200, false when it answered anything else or
    the request could not be made.
    """
    words = max(1, min(WARM_UP_WORDS, ctx // WARM_UP_CONTEXT_SHARE - WARM_UP_TOKENS))
    body = json.dumps(
        {
            "messages": [{"role": "user", "content": " ".join(["warm"] * words)}],
            "max_tokens": WARM_UP_TOKENS,
            "temperature": 0,
            "stream": False,
        }
    ).encode()
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        connection.request(
            "POST",
            sessionwire.RELAY_PATHS["chat_completions"],
            body=body,
            headers={"Content-Type": "application/json", **hubwire.bearer(key)},
        )
        answer = connection.getresponse()
        answer.read()
        return answer.status == http.HTTPStatus.OK
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()


def bind_relay(grant: sessionwire.RelayGrant) -> int | None:
    """Bind this rig's side of the hub's UDP relay to the granted ticket.

    The port the relay answered on, or ``None`` when no bind answer came — a socket
    error, a refused ticket or an expired one — which leaves the peer without a
    relay path.
    """
    try:
        answer = udpwire.bind_relay(grant.host, grant.port, grant.ticket)
    except (OSError, ValueError):
        return None
    return answer if isinstance(answer, int) else None


@cache
def _udpwire_source() -> str:
    """The source of :mod:`mcgyvr.rig.udpwire`, read once and kept.

    The tunnel container runs it with the tunnel image's own python, so the STUN and
    keepalive code sent there is the same code this agent runs here.
    """
    return Path(udpwire.__file__).read_text(encoding="utf-8")


@dataclass
class _Walk:
    """One peer's walk through its candidates and then its relay; a listen
    peer's is a wait for its handshake (``aim`` None), then, if it never came
    and the peer has one, its relay.

    ``aim`` is the endpoint the tunnel is aimed at for this peer now, ``attempt`` how
    long that aim is given, ``held`` the endpoint a handshake came back from, and
    ``result`` what the peer is finally reported as.
    """

    peer: tunnel.PeerPlan
    step: int
    aim: tuple[str, int] | None
    since: float
    attempt: float  # how long this peer's one candidate is aimed at
    relayed: bool = False
    result: sessionwire.PeerPath | None = None
    held: tuple[str, int] | None = None  # the endpoint a handshake came back from
    moved: bool = False
    rtt_us: int | None = None  # the ping's round trip on the working path, in us
    # Set when an endpoint answered small pings but lost every full-size one, so
    # from then on only an answer with a full-size packet is taken as the path.
    narrowed: bool = False
    why: str = ""  # why this peer's path was given up on, logged and told to the hub
    # Set when the walk ended with no path right after an endpoint was too narrow.
    too_narrow: bool = False
    # Whether the birthday dance for the candidate aimed at now has run.
    birthday_sent: bool = False


def candidate_time(
    attempt: float, connect: float, *, candidates: int, relay: bool
) -> float:
    """How long one candidate of this peer may be aimed at.

    The connect budget is split evenly over the candidates, and a peer that has a
    relay keeps back time for ``RELAY_ATTEMPTS`` of its attempts, at most half the
    budget; a candidate never gets more than the plain attempt either.
    """
    kept = min(RELAY_ATTEMPTS * attempt, connect / 2) if relay else 0.0
    return min(attempt, (connect - kept) / max(candidates, 1))


def _log(line: str) -> None:
    """Say one line of this agent's log on stderr, flushed as it is written."""
    print(line, file=sys.stderr, flush=True)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def trim_cache(folder: Path, max_mb: int) -> None:
    """Remove the oldest files of this folder until what is left fits ``max_mb``.

    Symlinks and anything that is not a regular file are left alone, and a file that
    will not stat or will not unlink is skipped rather than failing the trim.
    """
    found: list[tuple[float, int, Path]] = []
    for root, _dirs, files in os.walk(folder, followlinks=False):
        for name in files:
            path = Path(root) / name
            with contextlib.suppress(OSError):
                if path.is_symlink() or not path.is_file():
                    continue
                stat = path.stat()
                found.append((stat.st_mtime, stat.st_size, path))
    total = sum(size for _, size, _ in found)
    budget = max_mb << 20
    for _, size, path in sorted(found):
        if total <= budget:
            return
        with contextlib.suppress(OSError):
            path.unlink()
            total -= size


def _cpu_head_unfit(
    held: inventory.Inventory, asked: sessionwire.HeadStart, memory_mb: int
) -> str | None:
    """Why a whole model will not fit the memory lent to a cpu head, or None.

    A cpu head holds the model's weights and its KV cache in the lent RAM, which
    is the container's hard ``--memory`` cap, so a model whose weights and KV
    cache for the context asked already pass that cap cannot load. Runtime
    overhead beyond those is not counted, so a model this says fits may still be
    tight; one it refuses plainly does not fit.
    """
    info = next((m for m in held.models if m.name == asked.model), None)
    if info is None:
        return None
    mib = 1 << 20
    weights_mb = -(-info.size_bytes // mib)
    kv_mb = 0
    if info.kv_bytes_per_token is not None:
        kv_mb = -(-(asked.slots * asked.ctx * info.kv_bytes_per_token) // mib)
    need_mb = weights_mb + kv_mb
    if need_mb > memory_mb:
        return (
            f"model: {asked.model} needs {need_mb} MiB of RAM for its weights and "
            f"{asked.slots}x{asked.ctx} context, more than the {memory_mb} MiB lent"
        )
    return None


class Sessions:
    """The sessions this agent runs, and the handlers the hub's frames reach.

    Each session has a row, a thread that runs its operations one at a time, and the
    containers it owns. The handlers — ``prepare``, ``tunnel_up``, ``worker_start``,
    ``head_start``, ``query`` and ``stop`` — answer the hub at once from under the
    lock and leave the work to the session's thread, so a docker call never blocks
    the frame loop. The class keeps what the sessions share as well: which cards,
    tunnel ports and API ports are taken, the tensor cache and its ledger, and the
    grace timer that stops every session when the hub goes away.
    """

    def __init__(
        self,
        *,
        docker: Docker,
        machine: Machine,
        send: Callable[[str], bool],
        timing: Timing | None = None,
        clock: Callable[[], float] = time.monotonic,
        log: Callable[[str], None] = _log,
        native: SessionHost | None = None,
        rig_identity: identity.Identity | None = None,
        pins: identity.Pins | None = None,
    ) -> None:
        self.machine = machine
        self._log = log
        # The rig's identity key signs the tunnel key of each session it
        # prepares; the peers' keys are checked against the pins on tunnel_up.
        self._identity = rig_identity
        self._pins = pins
        self.timing = timing or Timing()
        # The hosts a session's parts run on: containers, and, for a Mac or
        # Windows rig lending with the native launcher, the mcgyvr-wg helper.
        self._docker_host = DockerHost(docker, machine.owner)
        self._native = native
        self._send = send
        self._clock = clock
        self._lock = threading.RLock()
        self._sessions: dict[str, _Session] = {}
        # The clock time each tunnel port went back into the pool, so a port can rest.
        self._port_left: dict[int, float] = {}
        self._closed = False
        self._grace: threading.Timer | None = None
        self._ended_hooks: list[Callable[[str], None]] = []
        self._prepare_hooks: list[Callable[[], None]] = []
        self._said: dict[str, str] = {}  # the session each frame id was about
        # The session whose containers have the tensor cache mounted, if any: one at a
        # time, since the folder is trimmed between holders, and a session that asks
        # while another holds it starts without one. Only a folder the ledger vouches
        # for is mounted, and it is made with mode 0700 when it is not there yet.
        self._cache_holder: _Session | None = None
        # The ledger of the tensor cache: the identity of every file the folder held
        # when it was last checked, saved beside it until the next boot. A folder that
        # the ledger does not vouch for is not mounted until a background check has
        # hashed what it does not know and removed what changed, so a head never loads
        # a file something else wrote. ``_cache_check`` is that check while it runs.
        self._cache_ledger = tensorcache.Ledger(
            None
            if machine.cache_dir is None
            else tensorcache.saved_beside(machine.cache_dir)
        )
        self._cache_check: threading.Thread | None = None
        self._cache_stop = threading.Event()
        # Which model each cache file was stored for, by the digest the hub names
        # it by, kept beside the folder; ``_weight_cache`` is what a hello reports
        # of it: the models whose every file the ledger vouched for when last read.
        self._cache_record = tensorcache.Record(
            None
            if machine.cache_dir is None
            else tensorcache.record_beside(machine.cache_dir)
        )
        self._weight_cache: tuple[str, ...] = (
            ()
            if machine.cache_dir is None
            else self._cache_record.digests(
                self._cache_ledger.vouched(machine.cache_dir)
            )
        )

    # The hooks the agent hangs on a session's preparation and on its end.

    def before_prepare(self, hook: Callable[[], None]) -> None:
        """Take a hook to call before a session prepares its tunnel container.

        The session calls it on its own thread and ignores whatever it raises.
        """
        self._prepare_hooks.append(hook)

    def on_end(self, hook: Callable[[str], None]) -> None:
        """Take a hook to call with a session's id once its containers are removed.

        It is called whether the session stopped or failed, after its cards and its
        port are free.
        """
        self._ended_hooks.append(hook)

    def running(self) -> tuple[str, ...]:
        """The ids of the sessions that are still live.

        As many as a hello may list, so a rig with more live sessions than the wire
        carries reports the first of them.
        """
        with self._lock:
            live = [s.id for s in self._sessions.values() if s.state in LIVE]
        return tuple(live[: protocol.MAX_SESSIONS_REPORTED])

    def weight_cache(self) -> tuple[str, ...]:
        """The digests of the models the tensor cache holds, newest last.

        A model is one a worker session that was told its digest stored files for,
        while the ledger vouches for every one of them; read when the agent started
        and after each check of the folder, so a hello says what the last check saw.
        """
        with self._lock:
            return self._weight_cache

    def head_port(self, session_id: str) -> int | None:
        """The loopback port of this session's head API, while the head is ready.

        ``None`` for another role, for a state other than ready, and for a session
        this rig does not know.
        """
        with self._lock:
            found = self._sessions.get(session_id)
            if found and found.role == "head" and found.state == "ready":
                return found.api_port
        return None

    def head_key(self, session_id: str) -> str | None:
        """The key this session's head API asks for, or ``None`` when it asks none
        or this rig knows no such head."""
        with self._lock:
            found = self._sessions.get(session_id)
            return found.head.api_key if found and found.head else None

    def head_slots(self, session_id: str) -> int:
        """The slots this session's head was asked for.

        The wire's default while no head was asked for, and for a session this rig
        does not know.
        """
        with self._lock:
            found = self._sessions.get(session_id)
            if found is not None and found.head_asked is not None:
                return found.head_asked.slots
        return sessionwire.DEFAULT_SLOTS

    def state_of(self, session_id: str) -> tuple[str, str | None]:
        """This session's state and role.

        The state is ``absent`` and the role ``None`` when this rig knows no such
        session.
        """
        with self._lock:
            found = self._sessions.get(session_id)
            return (found.state, found.role) if found else ("absent", None)

    def settle(self, timeout: float) -> bool:
        """Wait for the sessions to settle, or until the timeout passes.

        They have settled when no session has an operation in flight and no cache
        check is running; true when that was seen before the timeout, false when it
        was not.
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                if self._cache_check is None and all(
                    s.outstanding == 0 for s in self._sessions.values()
                ):
                    return True
            time.sleep(min(self.timing.poll_s, 0.01))
        return False

    def online(self) -> None:
        """The hub is back: cancel the grace timer and say the live sessions' state."""
        with self._lock:
            if self._grace is not None:
                self._grace.cancel()
                self._grace = None
            frames = [
                self._status(found, None)
                for found in self._sessions.values()
                if found.state in LIVE
            ]
        for frame in frames:
            self._say(frame)

    def waiting(self) -> bool:
        """Whether the agent is waiting for the hub to come back.

        True while a grace timer runs over a session that is still live, which is
        when the agent keeps running instead of stopping its sessions at once.
        """
        with self._lock:
            return self._grace is not None and self._live() is not None

    def hub_error(self, error: protocol.Error) -> None:
        """A frame the hub refused for a session it does not know.

        The frame this agent sent is looked up, and the live session it was about is
        asked to stop, since the hub has forgotten a session this rig still runs. Any
        other refusal is left alone.
        """
        if error.code != SessionCode.UNKNOWN_SESSION or error.re is None:
            return
        with self._lock:
            session_id = self._said.get(error.re)
            found = self._sessions.get(session_id) if session_id else None
            if found is not None and found.state in LIVE:
                self._ask_stop(found)

    def offline(self) -> None:
        """The hub is gone: start the grace timer, if one is not already running.

        When the timer fires, every live session is asked to stop; a hub that comes
        back first cancels it.
        """
        with self._lock:
            if self._grace is None and not self._closed:
                self._grace = threading.Timer(self.timing.grace_s, self._hub_lost)
                self._grace.daemon = True
                self._grace.start()

    def close(self) -> None:
        """Stop this agent's sessions and the work that outlives them.

        Every live session is asked to stop and its thread waited for, the cache
        check is ended, and the containers this agent's own process made are
        removed, so nothing this agent started keeps running after it exits.
        """
        with self._lock:
            self._closed = True
            if self._grace is not None:
                self._grace.cancel()
                self._grace = None
            live = [s for s in self._sessions.values() if s.state in LIVE]
            for found in live:
                self._ask_stop(found)
        for found in live:
            if found.thread is not None:
                found.thread.join(self.timing.stop_wait_s)
        self._cache_stop.set()
        with self._lock:
            check = self._cache_check
        if check is not None:
            check.join(self.timing.stop_wait_s)
        for host in self._hosts():
            with contextlib.suppress(pooled.PoolError):
                mine = [
                    o.name
                    for o in host.owned()
                    if o.agent_pid == self.machine.owner.agent_pid
                ]
                host.remove(mine)

    def sweep(self) -> list[str]:
        """Remove the containers no live agent owns, and name the ones removed.

        A container is swept when it carries no agent pid, when it is this agent's
        own, or when the agent that made it is gone — the leftovers of an agent that
        was killed. A native session's helper ends its parts and itself when the
        agent that started it is gone (its stdin closes); what it could not end is
        swept here by its record (:class:`mcgyvr.rig.userwg.NativeHost`).
        """
        left: list[str] = []
        for host in self._hosts():
            gone = [
                o.name
                for o in host.owned()
                if o.agent_pid is None
                or o.agent_pid == self.machine.owner.agent_pid
                or not _alive(o.agent_pid)
            ]
            host.remove(gone)
            left += gone
        return left

    # The frames the hub sends: the three that start a session's parts, and two more.

    def prepare(self, envelope: protocol.Envelope) -> str | None:
        """Answer a ``session_prepare``: lend this rig to the session asked for.

        A new session gets a tunnel port, the endpoints the tunnel is reached on and,
        for a head, a free loopback port for its API, and then a thread that prepares
        its tunnel container; a further prepare of the same session is queued behind
        the one in flight, and all of them are answered once the tunnel's hello is
        read. The hub is refused when this agent is stopping, when the role is not
        offered, when every card this rig lends is held by other sessions, when no
        tunnel port is free, or when no API port is free for a head. ``None`` means
        the answer comes later, from the session's thread.
        """
        asked = sessionwire.read_session_prepare(envelope)
        with self._lock:
            if self._closed:
                return sessionwire.refusal(
                    envelope.id, SessionCode.NOT_CAPABLE, "this agent is stopping"
                )
            share = self.machine.sharing()
            try:
                report = self.machine.report()
            except hardware.HardwareError:
                return sessionwire.refusal(
                    envelope.id,
                    SessionCode.NOT_CAPABLE,
                    "this machine could not be read",
                )
            native = share.native_here()
            if native and asked.role == "worker":
                return sessionwire.refusal(
                    envelope.id,
                    SessionCode.NOT_CAPABLE,
                    "role: a rig lending with launcher native lends the head "
                    "role alone, not the worker role",
                )
            if native and self._native is None:
                return sessionwire.refusal(
                    envelope.id,
                    SessionCode.NOT_CAPABLE,
                    "launcher: this agent runs no native sessions",
                )
            if asked.role not in share.session_roles(report):
                return sessionwire.refusal(
                    envelope.id,
                    SessionCode.NOT_CAPABLE,
                    f"role: this rig does not lend the {asked.role} role",
                )
            live = self._live_named(asked.session_id)
            if live is not None:
                if live.role != asked.role:
                    return sessionwire.refusal(
                        envelope.id,
                        protocol.ErrorCode.BAD_MESSAGE,
                        "role: the session was prepared as the other role",
                    )
                if live.hello is not None:
                    return self._prepared(live, envelope.id)
                live.pending.append(envelope.id)
                return None
            lent = {
                card.index
                for card in report.cards
                if share.lends(card.index, report) is not None
            }
            if lent and lent <= self._held():
                return sessionwire.refusal(
                    envelope.id,
                    SessionCode.BUSY,
                    "every card this rig lends is in another session",
                )
            # The addresses the tunnel is reached on: the setup's names, else every LAN
            # address of this host, cut to the endpoints the wire carries.
            hosts = endpoint_hosts(share, self.machine.interfaces)
            listen_port = self._tunnel_port(share)
            if listen_port is None:
                return sessionwire.refusal(
                    envelope.id,
                    SessionCode.BUSY,
                    "every tunnel port of this rig is in another session",
                )
            api_port = None
            if asked.role == "head":
                api_port = self._api_port()
                if api_port is None:
                    return sessionwire.refusal(
                        envelope.id,
                        SessionCode.BUSY,
                        "no loopback port is free for the head's API",
                    )
            session = _Session(
                id=asked.session_id,
                role=asked.role,
                traversal=asked.traversal,
                sharing=share,
                prepared_by=share,
                listen_port=listen_port,
                api_port=api_port,
                endpoints=tuple(
                    sessionwire.Endpoint(
                        host=h, port=listen_port, kind=endpoint_kind(h)
                    )
                    for h in hosts
                ),
                host=self._native if native and self._native else self._docker_host,
                pending=[envelope.id],
            )
            self._sessions.pop(asked.session_id, None)
            self._sessions[asked.session_id] = session
            self._forget_ended()
            session.thread = threading.Thread(
                target=self._run, args=(session,), daemon=True
            )
            self._queue(session, "prepare")
            session.thread.start()
            return None

    def tunnel_up(self, envelope: protocol.Envelope) -> str | None:
        """Answer a ``tunnel_up``: plan a tunnel to the session's peers, then walk it.

        The plan is made here, against every address this host has and the tunnel's
        own, so a plan the settings do not allow is refused at once; the walk itself
        runs on the session's thread, and this frame is answered when the walk is
        done — with the paths it found, or with a refusal naming the first peer no
        path reached. A repeated ask gets the report already made, or a place in the
        queue for it. ``None`` means the answer comes later.

        A peer's ``listen`` is read only when this rig named
        :data:`mcgyvr.hubwire.FEATURE_HUB_HEAD` for the session
        (:meth:`_features_of`), and
        such a peer is taken only by the session's head running in containers:
        a worker never answers a peer that dials in, and a native tunnel lets
        in only the hosts it aims at.
        """
        asked = sessionwire.read_tunnel_up(
            envelope, features=self._features_of(envelope)
        )
        with self._lock:
            session = self._live_named(asked.session_id)
            if session is None:
                return self._unknown(envelope.id)
            if session.hello is None:
                return sessionwire.refusal(
                    envelope.id, SessionCode.NOT_READY, "the session is being prepared"
                )
            if session.tunnel_asked is not None:
                if session.tunnel_asked != asked:
                    return sessionwire.refusal(
                        envelope.id,
                        protocol.ErrorCode.BAD_MESSAGE,
                        "the session's tunnel is up with other settings",
                    )
                if session.report is not None:
                    return sessionwire.tunnel_report(
                        envelope.id, session_id=session.id, peers=session.report
                    )
                session.reported_to.append(envelope.id)
                return None
            if any(peer.ring is not None for peer in asked.peers):
                if not self._takes_ring_peers():
                    return sessionwire.refusal(
                        envelope.id,
                        SessionCode.NOT_CAPABLE,
                        "peers: a ring peer, and this rig takes none",
                    )
                if session.role == "head":
                    # The head is the root of every ring route, never a link of
                    # it: a worker it needs is never optional to it.
                    return sessionwire.refusal(
                        envelope.id,
                        protocol.ErrorCode.BAD_MESSAGE,
                        "peers: a ring peer, and this rig is the session's head",
                    )
            if any(peer.listen for peer in asked.peers):
                if session.role != "head":
                    # Only the head answers a peer that dials in; a worker only
                    # ever dials out.
                    return sessionwire.refusal(
                        envelope.id,
                        protocol.ErrorCode.BAD_MESSAGE,
                        "peers: a listen peer, and this rig is not the session's head",
                    )
                if session.host is not self._docker_host:
                    return sessionwire.refusal(
                        envelope.id,
                        SessionCode.NOT_CAPABLE,
                        "peers: a listen peer, and this rig's native tunnel lets in "
                        "only the hosts it aims at",
                    )
            unvetted, dropped = self._vet_peers(asked)
            if unvetted is not None:
                self._log(f"session {session.id}: refused: {unvetted}")
                return sessionwire.refusal(
                    envelope.id, SessionCode.TUNNEL_FAILED, unvetted
                )
            own = self._own(session, session.hello)
            try:
                plan = tunnel.plan(
                    asked, listen_port=session.listen_port, own=own, drop=dropped
                )
            except tunnel.RefusedError as refused:
                return sessionwire.refusal(envelope.id, refused.code, refused.message)
            session.tunnel_asked = asked
            session.plan = plan
            session.reported_to.append(envelope.id)
            self._queue(session, "tunnel")
            return None

    def worker_start(self, envelope: protocol.Envelope) -> str:
        """Answer a ``worker_start``: lend the cards the session's workers start on.

        Each card must be one this rig lends, its port must be one an unprivileged
        server can bind, and no card may be held by another session. The work is
        queued on the session's thread and acked here; a repeat of the same ask is
        acked again.
        """
        asked = sessionwire.read_worker_start(envelope)
        with self._lock:
            session = self._live_named(asked.session_id)
            if session is None:
                return self._unknown(envelope.id)
            if session.role != "worker":
                return sessionwire.refusal(
                    envelope.id,
                    SessionCode.NOT_CAPABLE,
                    "this rig is the session's head",
                )
            if session.plan is None:
                return sessionwire.refusal(
                    envelope.id, SessionCode.NOT_READY, "the session's tunnel is not up"
                )
            if session.workers_asked is not None:
                if session.workers_asked == asked:
                    return sessionwire.ack(envelope.id)
                return sessionwire.refusal(
                    envelope.id,
                    protocol.ErrorCode.BAD_MESSAGE,
                    "the session's workers are started on other cards",
                )
            share = self.machine.sharing()
            build = chosen_build(share, asked.runtime_id)
            if isinstance(build, str):
                return sessionwire.refusal(envelope.id, SessionCode.NOT_CAPABLE, build)
            report = self.machine.report()
            workers = []
            for card in asked.cards:
                gpu = share.lends(card.card_index, report)
                if gpu is None:
                    return sessionwire.refusal(
                        envelope.id,
                        SessionCode.NOT_CAPABLE,
                        "cards: a card this rig does not lend",
                    )
                if card.port < sharing_module.LOWEST_PORT:
                    return sessionwire.refusal(
                        envelope.id,
                        protocol.ErrorCode.BAD_MESSAGE,
                        "cards.port: below the ports an unprivileged server binds",
                    )
                workers.append((card.card_index, gpu, card.port))
            taken = self._taken(session, [card.card_index for card in asked.cards])
            if taken is not None:
                return sessionwire.refusal(envelope.id, SessionCode.BUSY, taken)
            session.workers_asked = asked
            session.workers = tuple(workers)
            session.sharing = share
            session.build = build
            self._queue(session, "worker")
            return sessionwire.ack(envelope.id)

    def head_start(self, envelope: protocol.Envelope) -> str:
        """Answer a ``head_start``: check the model and the cards, then start the head.

        A head with any rpc device needs the session's tunnel up, so its plan must be
        made first; the model must be one this rig holds, and every local card must be
        one it lends and no other session holds. The work is queued on the session's
        thread and acked here; a repeat of the same ask is acked again.

        The hub-head fields are read only when this rig named
        :data:`HUB_HEAD_FEATURE` for the session (:meth:`_features_of`); a
        start that sets ``output_local`` is planned as a hub head
        (:meth:`_plan_hub_head`), and waves, a micro-batch or more than
        :data:`mcgyvr.hubwire.MAX_SLOTS` slots come with it alone.
        """
        asked = sessionwire.read_head_start(
            envelope, features=self._features_of(envelope)
        )
        with self._lock:
            session = self._live_named(asked.session_id)
            if session is None:
                return self._unknown(envelope.id)
            if session.role != "head":
                return sessionwire.refusal(
                    envelope.id, SessionCode.NOT_CAPABLE, "this rig is a session worker"
                )
            if session.hello is None:
                return sessionwire.refusal(
                    envelope.id, SessionCode.NOT_READY, "the session is being prepared"
                )
            needs_tunnel = any(
                isinstance(device, sessionwire.RpcDevice) for device in asked.devices
            )
            if session.plan is None and needs_tunnel:
                return sessionwire.refusal(
                    envelope.id, SessionCode.NOT_READY, "the session's tunnel is not up"
                )
            if session.head_asked is not None:
                if session.head_asked == asked:
                    return sessionwire.ack(envelope.id)
                return sessionwire.refusal(
                    envelope.id,
                    protocol.ErrorCode.BAD_MESSAGE,
                    "the session's head is started with other settings",
                )
            taken = self._taken(
                session,
                [
                    device.card_index
                    for device in asked.devices
                    if isinstance(device, sessionwire.LocalDevice)
                ],
            )
            if taken is not None:
                return sessionwire.refusal(envelope.id, SessionCode.BUSY, taken)
            planned = self._plan_head(session, asked, envelope.id)
            if isinstance(planned, str):
                return planned
            session.head_asked = asked
            session.head = planned
            session.sharing = self.machine.sharing()
            self._queue(session, "head")
            return sessionwire.ack(envelope.id)

    def query(self, envelope: protocol.Envelope) -> str:
        """Answer a ``session_query`` with the session's state and role.

        A session the rig does not know answers ``absent``, and one that has failed
        carries its error code and log excerpt; any other state says neither.
        """
        asked = sessionwire.read_session_query(envelope)
        with self._lock:
            found = self._sessions.get(asked.session_id)
            if found is None:
                return sessionwire.session_status(
                    envelope.id, session_id=asked.session_id, state="absent"
                )
            return self._status(found, envelope.id)

    def stop(self, envelope: protocol.Envelope) -> str:
        """Answer a ``session_stop`` by asking the session's thread to stop.

        The session tears its containers down and says ``stopped``; a session that is
        unknown or already ended is acked all the same. The reason the hub gives, if
        any, is said in the log, so the rig's log tells why a session was stopped.
        """
        asked = sessionwire.read_session_stop(envelope)
        with self._lock:
            found = self._sessions.get(asked.session_id)
            if found is not None and found.state in LIVE:
                why = asked.reason or "no reason given"
                self._log(f"session {found.id}: the hub stops it: {why}")
                self._ask_stop(found)
        return sessionwire.ack(envelope.id)

    # What is taken by whom, and the frames the sessions say.

    def _own(
        self, session: _Session, hello: pooled.TunnelHello
    ) -> list[ipaddress.IPv4Interface]:
        """This machine's own addresses, which a tunnel never aims at: every
        interface, the tunnel's own address, and, for a native session (whose
        system's interfaces are not read here), the hosts it is reached on."""
        own = [interface for _, interface in self.machine.interfaces()]
        own.append(ipaddress.IPv4Interface(hello.address))
        if session.host is not self._docker_host:
            own += [ipaddress.IPv4Interface(e.host) for e in session.endpoints]
        return own

    def _hosts(self) -> list[SessionHost]:
        """The hosts this agent's sessions may run on: containers, and the native
        host when the agent has one."""
        return [self._docker_host, *([self._native] if self._native else [])]

    def _live(self) -> _Session | None:
        for found in self._sessions.values():
            if found.state in LIVE:
                return found
        return None

    def _holding(self, but: _Session | None = None) -> list[_Session]:
        """The sessions that have not torn down yet, bar the one named.

        A session that has torn down has released its cards and its port, so it no
        longer holds anything even while it is still in the table.
        """
        return [
            found
            for found in self._sessions.values()
            if found is not but and not found.released
        ]

    def _held(self, but: _Session | None = None) -> frozenset[int]:
        """The card indexes every session holds, bar the one named."""
        return frozenset(card for found in self._holding(but) for card in found.cards)

    def _tunnel_port(self, share: sharing_module.Sharing) -> int | None:
        """A tunnel port for a new session, or ``None`` when none can be had.

        No port may be held by a session that has not torn down, and the live
        sessions are capped at ``MAX_LIVE_SESSIONS``. A port rests ``port_rest_s``
        after its last session before another session prefers it; when every free
        port is still resting the one that rested longest is taken, and the log says
        how short that rest was.
        """
        holding = self._holding()
        if sum(found.state in LIVE for found in holding) >= MAX_LIVE_SESSIONS:
            return None
        held = {found.listen_port for found in holding}
        free = [p for p in share.tunnel_ports() if p not in held]
        if not free:
            return None
        now, rest = self._clock(), self.timing.port_rest_s
        for port in free:
            left = self._port_left.get(port)
            if left is None or now - left >= rest:
                return port
        port = min(free, key=lambda p: self._port_left[p])
        self._log(
            f"tunnel port {port} is taken again {now - self._port_left[port]:.0f} s "
            f"after its last session: every free port was held in the last "
            f"{rest:.0f} s"
        )
        return port

    def _api_port(self) -> int | None:
        """A loopback port no session holds yet, or ``None`` when none is drawn.

        The machine is asked for a free port ``API_PORT_TRIES`` times, and a port a
        session that has not torn down holds is drawn again; every draw taken means
        no head can start here now.
        """
        held = {found.api_port for found in self._holding()}
        for _ in range(API_PORT_TRIES):
            port = self.machine.free_port()
            if port not in held:
                return port
        return None

    def _taken(self, session: _Session, cards: Sequence[int]) -> str | None:
        """The refusal that names the first of these cards another session holds.

        ``None`` when none of the cards is held, which is when the session may have
        them.
        """
        held = self._held(session)
        for card in cards:
            if card in held:
                return f"cards: card {card} is in another session"
        return None

    def _live_named(self, session_id: str) -> _Session | None:
        found = self._sessions.get(session_id)
        return found if found is not None and found.state in LIVE else None

    def _unknown(self, re: str) -> str:
        return sessionwire.refusal(
            re,
            SessionCode.UNKNOWN_SESSION,
            "session_id: this rig is in no such session",
        )

    def _forget_ended(self) -> None:
        ended = [
            s.id for s in self._sessions.values() if s.state not in LIVE and s.released
        ]
        for session_id in ended[: max(0, len(ended) - ENDED_KEPT)]:
            del self._sessions[session_id]

    def _queue(self, session: _Session, op: str) -> None:
        session.outstanding += 1
        session.ops.put(op)

    def _ask_stop(self, session: _Session) -> None:
        if not session.stopping.is_set():
            session.stopping.set()
            self._queue(session, "stop")

    def _prepared(self, session: _Session, re: str) -> str:
        assert session.hello is not None
        public_key = session.hello.public_key
        return sessionwire.session_prepared(
            re,
            session_id=session.id,
            public_key=public_key,
            listen_port=session.listen_port,
            endpoints=session.endpoints,
            stun_rtt_us=session.stun_rtt_us,
            public_key_sig=(
                self._identity.sign_session_key(session.id, public_key)
                if self._identity is not None
                else None
            ),
        )

    def _features_of(self, envelope: protocol.Envelope) -> tuple[str, ...]:
        """The features a frame about a session is read by: those this rig
        offered for it (:func:`named_features` of the settings the session was
        prepared under), or, for a session this rig does not hold, those it
        names now. So a setting changed after the session was planned does not
        change how the hub's frames for it are read."""
        named = envelope.body.get("session_id")
        with self._lock:
            held = self._live_named(named) if isinstance(named, str) else None
            share = (
                (held.prepared_by or held.sharing)
                if held is not None
                else self.machine.sharing()
            )
        return named_features(share, rig_builds(share))

    def _takes_ring_peers(self) -> bool:
        """Whether this rig names :data:`RING_PEERS_FEATURE`: its owner turned the
        ring links on, and its sessions run in containers (a native rig's helper
        serves no worker, :func:`offer`)."""
        share = self.machine.sharing()
        return share.ring_links and not share.native_here()

    def _vet_peers(
        self, asked: sessionwire.TunnelUp
    ) -> tuple[str | None, tuple[str, ...]]:
        """Why the peers of `asked` are refused, or None once each peer the
        session needs is taken (:func:`mcgyvr.rig.identity.vet_peer`) and every
        new identity key among them is pinned: the pins are written at most
        once. With it, the ring peers that are not taken, to be left out of
        the tunnel.

        A ring peer is held to the pins but never writes one: one the check
        refuses is left out and logged, never refusing the tunnel the session
        needs, and one taken pins nothing, so an optional link the session
        never waits on cannot fill or set a pin a later peer is checked against.

        A peer taken with no identity key is logged, one line each: it is an
        agent from before identity keys, or a hub that left the key out, and
        nothing else would show that the peer went unchecked."""
        try:
            known = self._pins.all() if self._pins is not None else {}
            dropped: list[str] = []
            # Every peer the session needs first, so its refusal is the one given.
            for peer in sorted(asked.peers, key=lambda p: p.ring is not None):
                why = identity.vet_peer(
                    rig_id=peer.rig_id,
                    public_key=peer.public_key,
                    identity_key=peer.identity_key,
                    signature=peer.public_key_sig,
                    session_id=asked.session_id,
                    pinned=known.get(peer.rig_id),
                )
                if why is None:
                    continue
                if peer.ring is None:
                    return why, ()
                self._log(
                    f"session {asked.session_id}: ring peer {peer.rig_id} left out "
                    f"of the tunnel: {why}"
                )
                dropped.append(peer.rig_id)
            for peer in asked.peers:
                if peer.identity_key is None and peer.rig_id not in dropped:
                    self._log(
                        f"session {asked.session_id}: peer {peer.rig_id} sent no "
                        "identity key (an agent from before identity keys, or a "
                        "hub that left it out); taken unpinned"
                    )
            met = {
                peer.rig_id: peer.identity_key
                for peer in asked.peers
                if peer.identity_key is not None
                and peer.rig_id not in known
                and peer.ring is None
            }
            if self._pins is not None and met:
                for rig_id in sorted(self._pins.pin_all(met)):
                    self._log(
                        f"note: {self._pins.path} holds {identity.MAX_PINS} peers; "
                        f"peer {rig_id} is checked but not pinned"
                    )
        except credentials.CredentialsError as exc:
            return f"the pinned peers cannot be read: {exc}", ()
        except OSError as exc:
            return f"the pinned peers cannot be written: {exc.strerror or exc}", ()
        return None, tuple(dropped)

    def _status(self, session: _Session, re: str | None) -> str:
        failed = session.state == "failed"
        return sessionwire.session_status(
            re,
            session_id=session.id,
            state=session.state,
            role=session.role,
            error_code=session.error_code if failed else None,
            log_excerpt=session.log_excerpt if failed else "",
        )

    def _move(self, session: _Session, to: str) -> None:
        with self._lock:
            if to not in TRANSITIONS[session.state]:
                raise _FailureError(
                    SessionCode.START_FAILED,
                    f"a session cannot move from {session.state} to {to}",
                )
            session.state = to

    def _plan_head(
        self, session: _Session, asked: sessionwire.HeadStart, re: str
    ) -> pooled.HeadSpec | str:
        assert session.hello is not None
        share = self.machine.sharing()
        build = chosen_build(share, asked.runtime_id)
        if isinstance(build, str):
            return sessionwire.refusal(re, SessionCode.NOT_CAPABLE, build)
        report = self.machine.report()
        held = self.machine.inventory()
        relative = inventory.resolve(held, asked.model)
        runtime = (
            build.image
            if build is not None and build.image is not None
            else session.host.head_runtime(share)
        )
        if relative is None or held.folder is None or runtime is None:
            return sessionwire.refusal(
                re, SessionCode.MODEL_MISSING, "model: not a model this rig holds"
            )
        if asked.output_local:
            return self._plan_hub_head(
                session,
                asked,
                re,
                share=share,
                build=build,
                folder=held.folder,
                model=relative,
                info=next((m for m in held.models if m.name == asked.model), None),
            )
        if (
            asked.waves is not None
            or asked.ubatch is not None
            or asked.slots > hubwire.MAX_SLOTS
        ):
            # Read only by a rig that names the hub-head feature: they come
            # with the head that puts its output on its loopback, never alone.
            return sessionwire.refusal(
                re,
                protocol.ErrorCode.BAD_MESSAGE,
                f"{hubwire.HEAD_OUTPUT_LOCAL_FIELD}: waves, a micro-batch and more "
                f"than {hubwire.MAX_SLOTS} slots are for a head whose output is "
                "on its loopback",
            )
        if any(isinstance(d, sessionwire.CpuDevice) for d in asked.devices):
            # A whole model on the host's cores and memory, no card: the lend
            # caps the container (`head_limits`), -ngl 0 keeps every layer on the
            # CPU (`-dev none`), and no tunnel or rpc worker is in play.
            lent = {resource.kind: resource for resource in share.lent(report)}
            if hubwire.RESOURCE_RAM not in lent or hubwire.RESOURCE_CPU not in lent:
                # The decision runs a whole model on *lent* cores and RAM; a rig
                # that lends neither (a card lender, say) is no cpu head's host,
                # whatever a hub sends — the agent holds the lend for the owner.
                return sessionwire.refusal(
                    re,
                    SessionCode.NOT_CAPABLE,
                    "devices: this rig lends no memory and cores",
                )
            memory_mb, cpus = share.head_limits(report)
            unfit = _cpu_head_unfit(held, asked, memory_mb)
            if unfit is not None:
                return sessionwire.refusal(re, SessionCode.INSUFFICIENT_MEMORY, unfit)
            session.rpc = ()
            session.head_file = held.folder / relative
            return pooled.HeadSpec(
                session_id=session.id,
                image=runtime,
                binary=share.head_binary,
                gpus=(),
                models_dir=held.folder,
                model=relative,
                name=asked.model,
                ctx=asked.ctx,
                slots=asked.slots,
                n_gpu_layers=0,
                devices=(pooled.CPU_DEVICE,),
                tensor_split=(),
                rpc=(),
                bind=session.host.head_bind(session.hello),
                memory_mb=memory_mb,
                cpus=cpus,
            )
        local: list[int] = []
        for device in asked.devices:
            if isinstance(device, sessionwire.LocalDevice):
                gpu = share.lends(device.card_index, report)
                if gpu is None:
                    return sessionwire.refusal(
                        re,
                        SessionCode.NOT_CAPABLE,
                        "devices: a card this rig does not lend",
                    )
                local.append(gpu)
        if not share.lends_a_card(report) and any(
            isinstance(device, sessionwire.RpcDevice) for device in asked.devices
        ):
            # Memory and cores serve a whole model: a rig lending no card heads
            # no pipeline, so rpc devices are not for it.
            return sessionwire.refusal(
                re,
                SessionCode.NOT_CAPABLE,
                "devices: a rig that lends no card heads whole models only",
            )
        gpus = sorted(local)
        names: list[str] = []
        rpc: list[tuple[str, int]] = []
        for device in asked.devices:
            if isinstance(device, sessionwire.LocalDevice):
                gpu = share.lends(device.card_index, report)
                assert gpu is not None
                name = session.host.local_device(gpus.index(gpu))
                if name is None:
                    return sessionwire.refusal(
                        re,
                        SessionCode.NOT_CAPABLE,
                        "devices: this rig's native build cannot name its cards "
                        "in the order the hub numbers them",
                    )
                names.append(name)
                continue
            if not isinstance(device, sessionwire.RpcDevice):
                continue  # a cpu device heads alone and is handled above
            if (
                session.plan is None
                or session.plan.peer_of(device.host) is None
                or device.host == session.plan.address.ip
            ):
                return sessionwire.refusal(
                    re,
                    protocol.ErrorCode.BAD_MESSAGE,
                    "devices: an rpc device outside the session's tunnel",
                )
            names.append(f"RPC{len(rpc)}")
            rpc.append((str(device.host), device.port))
        session.rpc = tuple(rpc)
        session.head_file = held.folder / relative
        # The head runs under the lend as the hello advertised it.
        memory_mb, cpus = share.head_limits(report)
        session.build = build
        ring = build is not None and build.wire.ring
        return pooled.HeadSpec(
            session_id=session.id,
            image=runtime,
            binary=(
                build.head_binary
                if build is not None and build.head_binary
                else share.head_binary
            ),
            gpus=tuple(gpus),
            models_dir=held.folder,
            model=relative,
            name=asked.model,
            ctx=asked.ctx,
            slots=asked.slots,
            n_gpu_layers=asked.n_gpu_layers,
            devices=tuple(names),
            tensor_split=asked.tensor_split,
            rpc=tuple(f"{host}:{port}" for host, port in rpc),
            bind=session.host.head_bind(session.hello),
            memory_mb=memory_mb,
            cpus=cpus,
            api_key=session.host.head_key(),
            build=build.wire.id if build is not None else None,
            ring=ring,
            star_only=ring and asked.ring is False,
        )

    def _plan_hub_head(
        self,
        session: _Session,
        asked: sessionwire.HeadStart,
        re: str,
        *,
        share: sharing_module.Sharing,
        build: RigBuild | None,
        folder: Path,
        model: str,
        info: protocol.ModelInfo | None,
    ) -> pooled.HeadSpec | str:
        """Plan a hub head: every layer on the session's rpc devices, the
        output layer on an output worker on this rig's loopback, no card.

        The output worker is the last rpc device (``RPC<n>``, after the n the
        hub names), with a share of 0 and ``--output-dev`` on it; the head runs
        star only, at the start's micro-batch and slots, in its waves when it
        names them. It is refused unless the owner still gives the consent,
        the session runs in containers on a build that can run the role
        (:func:`hub_head_build`), the start runs star only and names rpc
        devices alone with every layer on them, and the rig lends memory and
        at least ``HUB_HEAD_CORES + 1`` cores: the head keeps
        ``HUB_HEAD_CORES``, its output worker computes on the rest, and the
        memory lent is split between the two. Each hub head is sized from the
        whole lend and holds it until its teardown (:meth:`_lend_held`), so a
        second one is refused ``busy`` while the first lives. The head runs
        with ``GGML_RPC_STAR_ONLY`` whatever its build's ring says: star only is
        the rule here, and the fork reads the variable on any of its builds."""
        assert session.hello is not None
        if not share.hub_head:
            return sessionwire.refusal(
                re,
                SessionCode.NOT_CAPABLE,
                "hub_head: the owner gives no consent to head sessions for rigs "
                "that dial in",
            )
        if session.host is not self._docker_host:
            return sessionwire.refusal(
                re,
                SessionCode.NOT_CAPABLE,
                f"{hubwire.HEAD_OUTPUT_LOCAL_FIELD}: a native head runs no output "
                "worker",
            )
        if build is None or not hub_head_build(build):
            named = f"build {build.wire.id}" if build is not None else "this build"
            return sessionwire.refusal(
                re,
                SessionCode.NOT_CAPABLE,
                f"{hubwire.HEAD_OUTPUT_LOCAL_FIELD}: {named} cannot put the output "
                "layer on the loopback and run its slots in waves",
            )
        if asked.ring is not False:
            return sessionwire.refusal(
                re,
                protocol.ErrorCode.BAD_MESSAGE,
                f"{hubwire.HEAD_RING_FIELD}: a head whose output is on its loopback "
                "runs star only (ring false)",
            )
        remote = [d for d in asked.devices if isinstance(d, sessionwire.RpcDevice)]
        if len(remote) != len(asked.devices):
            return sessionwire.refusal(
                re,
                protocol.ErrorCode.BAD_MESSAGE,
                f"{hubwire.HEAD_OUTPUT_LOCAL_FIELD}: a head whose output is on its "
                "loopback holds no card and names rpc devices alone",
            )
        # every layer on the remote devices, the output too: n_layers + 1, or
        # the wire's default for a model whose layer count is not known
        layers = None if info is None else info.n_layers
        needed = hubwire.DEFAULT_GPU_LAYERS if layers is None else layers + 1
        if asked.n_gpu_layers < needed:
            return sessionwire.refusal(
                re,
                protocol.ErrorCode.BAD_MESSAGE,
                f"n_gpu_layers: a head whose output is on its loopback keeps no "
                f"layer on its own cores ({needed} or more)",
            )
        for device in remote:
            if (
                session.plan is None
                or session.plan.peer_of(device.host) is None
                or device.host == session.plan.address.ip
            ):
                return sessionwire.refusal(
                    re,
                    protocol.ErrorCode.BAD_MESSAGE,
                    "devices: an rpc device outside the session's tunnel",
                )
        report = self.machine.report()
        lent = {resource.kind: resource for resource in share.lent(report)}
        memory_mb, cpus = share.head_limits(report)
        if hubwire.RESOURCE_RAM not in lent or cpus is None or cpus <= HUB_HEAD_CORES:
            return sessionwire.refusal(
                re,
                SessionCode.NOT_CAPABLE,
                f"devices: a hub head needs memory and at least {HUB_HEAD_CORES + 1} "
                "cores lent",
            )
        held_mb, held_cores = self._lend_held(session)
        if held_mb + memory_mb > memory_mb or held_cores + cpus > cpus:
            # Each hub head is sized from the whole lend, so a second one does
            # not fit beside the first until it ends; cards held by another
            # session are refused the same way.
            return sessionwire.refusal(
                re,
                SessionCode.BUSY,
                "devices: the memory and cores this rig lends are held by another "
                "hub-head session",
            )
        output_mb = memory_mb // 2
        rpc = tuple((str(d.host), d.port) for d in remote)
        loopback = f"{pooled.LOOPBACK}:{pooled.OUTPUT_PORT}"
        output_dev = f"RPC{len(rpc)}"
        assert build.image is not None
        session.rpc = rpc
        session.head_file = folder / model
        session.build = build
        session.output = pooled.OutputSpec(
            session_id=session.id,
            image=build.image,
            binary=build.worker_binary or share.worker_binary,
            threads=cpus - HUB_HEAD_CORES,
            memory_mb=output_mb,
        )
        return pooled.HeadSpec(
            session_id=session.id,
            image=build.image,
            binary=build.head_binary or share.head_binary,
            gpus=(),
            models_dir=folder,
            model=model,
            name=asked.model,
            ctx=asked.ctx,
            slots=asked.slots,
            n_gpu_layers=asked.n_gpu_layers,
            devices=(*(f"RPC{i}" for i in range(len(rpc))), output_dev),
            tensor_split=(*asked.tensor_split, 0),
            rpc=(*(f"{host}:{port}" for host, port in rpc), loopback),
            bind=session.host.head_bind(session.hello),
            memory_mb=memory_mb - output_mb,
            cpus=HUB_HEAD_CORES,
            api_key=session.host.head_key(),
            build=build.wire.id,
            ring=build.wire.ring,
            star_only=True,
            ubatch=asked.ubatch if asked.ubatch is not None else pooled.HEAD_UBATCH,
            output_dev=output_dev,
            waves=asked.waves,
        )

    def _lend_held(self, but: _Session) -> tuple[int, int]:
        """The memory (MiB) and cores the hub heads that have not torn down
        hold, bar the one named: each holds what its head and its output
        worker were sized at, until its teardown releases it."""
        memory_mb = cores = 0
        for found in self._holding(but):
            if found.output is not None and found.head is not None:
                memory_mb += found.head.memory_mb + found.output.memory_mb
                cores += (found.head.cpus or 0) + found.output.threads
        return memory_mb, cores

    def _hub_lost(self) -> None:
        with self._lock:
            self._grace = None
            for found in list(self._sessions.values()):
                if found.state in LIVE:
                    self._ask_stop(found)

    # Saying frames, running one operation of a session, and the failures that end one.

    def _say(self, frame: str) -> None:
        try:
            message = json.loads(frame)
            said = message["id"], message["body"]["session_id"]
        except (ValueError, KeyError, TypeError):
            said = None
        if said is not None:
            with self._lock:
                self._said[said[0]] = said[1]
                while len(self._said) > SAID_KEPT:
                    del self._said[next(iter(self._said))]
        self._send(frame)

    def _run(self, session: _Session) -> None:
        try:
            while True:
                try:
                    op = session.ops.get(timeout=self.timing.tick_s)
                except queue.Empty:
                    op = None
                try:
                    if session.stopping.is_set():
                        self._end(session)
                        return
                    if op is None:
                        self._tick(session)
                    else:
                        self._do(session, op)
                except _FailureError as failure:
                    self._fail(session, failure)
                    return
                except pooled.PoolError as failure:
                    code = (
                        SessionCode.TUNNEL_FAILED
                        if op in ("prepare", "tunnel")
                        else SessionCode.START_FAILED
                    )
                    self._fail(session, _FailureError(code, str(failure)))
                    return
                except Exception as failure:  # a bug here, not a docker failure
                    self._fail(
                        session,
                        _FailureError(
                            SessionCode.START_FAILED,
                            f"the agent failed ({failure.__class__.__name__})",
                        ),
                    )
                    return
                finally:
                    if op is not None:
                        with self._lock:
                            session.outstanding = max(0, session.outstanding - 1)
        finally:
            with self._lock:
                session.outstanding = 0

    def _do(self, session: _Session, op: str) -> None:
        steps: dict[str, Callable[[_Session], None]] = {
            "prepare": self._do_prepare,
            "tunnel": self._do_tunnel,
            "worker": self._do_worker,
            "head": self._do_head,
        }
        if op in steps:
            steps[op](session)

    def _pause(self, session: _Session) -> bool:
        """Wait one poll, renewing the tunnel's lease first.

        True when the session has been asked to stop, which is how a long step ends
        early.
        """
        self._renew(session)
        return session.stopping.wait(self.timing.poll_s)

    def _renew(self, session: _Session) -> None:
        now = self._clock()
        if session.hello is None or now - session.renewed_at < self.timing.renew_s:
            return
        session.renewed_at = now
        if not session.host.renew_lease(session.tunnel_name):
            raise _FailureError(
                SessionCode.TUNNEL_FAILED
                if session.state != "ready"
                else SessionCode.UPSTREAM_FAILED,
                "the session's tunnel ended",
                session.host.logs(session.tunnel_name, LOG_LINES),
            )

    def _tick(self, session: _Session) -> None:
        self._renew(session)
        if session.state == "ready":
            self._watch(session)
        now = self._clock()
        if session.state != "ready" or now - session.checked_at < self.timing.monitor_s:
            return
        session.checked_at = now
        for name in list(session.containers):
            if session.host.state(name) != "running":
                raise _FailureError(
                    SessionCode.UPSTREAM_FAILED,
                    f"{name.rsplit('-', 1)[-1]}: the container ended",
                    session.host.logs(name, LOG_LINES),
                )

    def _watch(self, session: _Session) -> None:
        """Follow the traffic to this head's rpc peers.

        Each peer is watched by the transfer count the tunnel reports for its key: a
        count that grew since the last look is the peer being heard, and a peer not
        heard for ``peer_lost_s`` fails the session as ``no_path``. The counts of the
        watched peers are also the ``sent`` total the stall check reads.
        """
        if session.role != "head" or not session.rpc or session.plan is None:
            return
        now = self._clock()
        if now - session.watched_at < self.timing.monitor_s:
            return
        session.watched_at = now
        watched: dict[str, str] = {}
        for host, _ in session.rpc:
            peer = session.plan.peer_of(ipaddress.IPv4Address(host))
            if peer is not None:
                watched.setdefault(peer.public_key, host)
        for key in watched:
            session.heard.setdefault(key, (-1, now))
        quiet = [
            host
            for key, host in watched.items()
            if now - session.heard[key][1] >= self.timing.monitor_s
        ]
        try:
            received, sent = session.host.transfer(session.tunnel_name, quiet)
        except pooled.PoolError:
            received, sent = {}, {}
        if any(key in sent for key in watched):
            session.sent = sum(sent.get(key, 0) for key in watched)
        now = self._clock()
        for key, host in watched.items():
            last, at = session.heard[key]
            got = received.get(key)
            if got is not None and got > last:
                session.heard[key] = (got, now)
            elif now - at > self.timing.peer_lost_s:
                raise _FailureError(
                    SessionCode.NO_PATH,
                    f"the worker at {host} was not heard from over the tunnel "
                    f"for {now - at:.0f} s",
                    session.host.logs(
                        pooled.container_name(session.id, "head"), LOG_LINES
                    ),
                )

    def _moving(self, session: _Session) -> None:
        """Fail the load as stalled when the tunnel stops sending the head's workers.

        The transfer total is compared with the one seen last: a mebibyte more means
        the load is moving and the wait starts again, and less than that for longer
        than ``stall_s`` fails the session as ``load_stalled``. The longest stretch
        the load went without moving is kept for the log line.
        """
        if session.sent is None:
            return
        now = self._clock()
        if session.moved is None:
            session.moved = (session.sent, now)
            return
        before, at = session.moved
        if session.sent - before >= LOAD_STALL_BYTES:
            session.quiet_s = max(session.quiet_s, now - at)
            session.moved = (session.sent, now)
        elif now - at > self.timing.stall_s:
            session.quiet_s = max(session.quiet_s, now - at)
            raise _FailureError(
                SessionCode.LOAD_STALLED,
                f"the load stalled: the tunnel sent the workers "
                f"{max(0, session.sent - before)} bytes in {now - at:.1f} s, "
                f"under the {LOAD_STALL_BYTES} that count as moving in "
                f"{self.timing.stall_s:g} s",
                session.host.logs(pooled.container_name(session.id, "head"), LOG_LINES),
            )

    def _loaded(self, session: _Session, started: float, how: str) -> None:
        """Say in the log how the head's load went.

        How long it took, how it ended, and the longest it went without sending its
        workers ``LOAD_STALL_BYTES``; a load whose transfer counts were never read
        says nothing.
        """
        if session.sent is None:
            return
        now = self._clock()
        if session.moved is not None:
            session.quiet_s = max(session.quiet_s, now - session.moved[1])
        self._log(
            f"session {session.id}: the head's load {how} after "
            f"{now - started:.0f} s; the longest it took to send its workers "
            f"{LOAD_STALL_BYTES} bytes was {session.quiet_s:.0f} s "
            f"(stalled past {self.timing.stall_s:g} s)"
        )

    def _warm(self, session: _Session, name: str) -> None:
        """Warm the head, watching the session while the warm-up request runs.

        The request runs on a thread of its own, since it can take minutes; until it
        is done the head must still be running and its rpc peers are watched. The
        wait ends when the warm-up is done, when ``warm_s`` passes, or when the
        session is asked to stop.
        """
        assert session.api_port is not None and session.head is not None
        port, ctx, key = session.api_port, session.head.ctx, session.head.api_key
        done = threading.Event()

        def run() -> None:
            try:
                self.machine.warm_up(port, ctx, key)
            finally:
                done.set()

        threading.Thread(target=run, daemon=True).start()
        deadline = self._clock() + self.timing.warm_s
        while True:
            if session.host.state(name) != "running":
                raise _FailureError(
                    SessionCode.START_FAILED,
                    "the head ended while it was warmed",
                    session.host.logs(name, LOG_LINES),
                )
            self._output_runs(session, "while the head was warmed")
            if done.is_set() or self._clock() > deadline:
                return
            self._watch(session)
            if self._pause(session):
                return

    def _do_prepare(self, session: _Session) -> None:
        for hook in self._prepare_hooks:
            with contextlib.suppress(Exception):
                hook()
        host = session.host
        image = host.tunnel_image()
        name = session.tunnel_name
        host.remove([name])
        spec = pooled.TunnelSpec(
            session_id=session.id,
            image=image,
            listen_port=session.listen_port,
            publish=tuple(e.host for e in session.endpoints),
            api_port=session.api_port,
            lease_s=self.timing.lease_s,
        )
        session.containers.append(name)
        host.start_tunnel(spec)
        deadline = self._clock() + self.timing.prepare_s
        while True:
            hello = host.tunnel_hello(name)
            if hello is not None:
                break
            if host.state(name) != "running":
                raise _FailureError(
                    SessionCode.TUNNEL_FAILED,
                    "the tunnel container ended before it was ready",
                    host.logs(name, LOG_LINES),
                )
            if self._clock() > deadline:
                raise _FailureError(
                    SessionCode.TUNNEL_FAILED, "the tunnel was not ready in time"
                )
            if session.stopping.wait(self.timing.poll_s):
                return
        if not sessionwire.WIREGUARD_KEY.fullmatch(hello.public_key):
            raise _FailureError(
                SessionCode.TUNNEL_FAILED, "the tunnel's key does not read"
            )
        try:
            ipaddress.IPv4Interface(hello.address)
            ipaddress.IPv4Address(hello.gateway)
        except ValueError as exc:
            raise _FailureError(
                SessionCode.TUNNEL_FAILED, "the tunnel's addresses do not read"
            ) from exc
        if session.traversal is not None:
            session.stun_rtt_us = self._ask_responders(session, hello)
        with self._lock:
            session.hello = hello
            session.renewed_at = self._clock()
            self._move(session, "prepared")
            waiting, session.pending = session.pending, []
        for re in waiting:
            self._say(self._prepared(session, re))

    def _ask_responders(
        self, session: _Session, hello: pooled.TunnelHello
    ) -> int | None:
        """Ask this session's STUN servers for a round trip, from inside the tunnel.

        Only the first ``MAX_STUN_ENDPOINTS`` servers that may be aimed at are asked,
        over the tunnel's own listen port; the keepalive then holds the binding open
        for ``KEEP_FOR_S``. The answer is the shortest round trip in microseconds, or
        ``None`` when no server answered or the container could not be run — a
        session without a traversal reading is still a session.
        """
        assert session.traversal is not None
        own = self._own(session, hello)
        servers: list[tuple[str, int]] = []
        for endpoint in session.traversal.stun[: sessionwire.MAX_STUN_ENDPOINTS]:
            host = sessionwire._ipv4(endpoint.host)
            if host is not None and tunnel.may_aim_at(host, None, own):
                servers.append((str(host), endpoint.port))
        if not servers:
            return None
        port, token = session.listen_port, session.traversal.token.hex()
        name = session.tunnel_name
        try:
            said = session.host.stun(name, port, token, servers)
            session.host.keep(name, port, token, servers)
        except pooled.PoolError:
            return None
        asked = {(h, str(p)) for h, p in servers}
        rtts = [
            min(us, sessionwire.MAX_RTT_US)
            for host, at, us in said
            if (host, at) in asked and us >= 0
        ]
        return min(rtts) if rtts else None

    def _do_tunnel(self, session: _Session) -> None:
        assert session.plan is not None and session.tunnel_asked is not None
        plan, asked = session.plan, session.tunnel_asked
        session.host.tunnel_up(session.tunnel_name, plan)
        attempt = (
            asked.attempt_s if asked.attempt_s is not None else self.timing.attempt_s
        )
        connect = (
            asked.connect_timeout_s
            if asked.connect_timeout_s is not None
            else self.timing.connect_s
        )
        now = self._clock()
        deadline = now + connect
        walks = []
        for peer in plan.peers:
            first = peer.candidates[0] if peer.candidates else None
            walks.append(
                _Walk(
                    peer=peer,
                    step=0,
                    aim=(str(first.host), first.port) if first else None,
                    since=now,
                    attempt=candidate_time(
                        attempt,
                        connect,
                        candidates=len(peer.candidates),
                        relay=peer.relay is not None,
                    ),
                )
            )
        while True:
            open_ = [w for w in walks if w.result is None]
            if not open_:
                break
            pokes = [
                str(w.peer.tunnel_host)
                for w in open_
                if w.aim is not None and w.peer.tunnel_host is not None
            ]
            try:
                seen = session.host.peers(session.tunnel_name, pokes)
            except pooled.PoolError:
                seen = None
            now = self._clock()
            for walk in open_:
                if walk.aim is not None and not walk.relayed and not walk.birthday_sent:
                    candidate = walk.peer.candidates[walk.step]
                    if candidate.endpoint.kind in tunnel.BIRTHDAY_KINDS:
                        walk.birthday_sent = True
                        self._birthday(session, walk, candidate)
            changed = False
            for walk in open_:
                key = walk.peer.public_key
                # A listen peer is not aimed at: it is waited for, and its own
                # handshake is what brings it, from wherever it dials in; the
                # handshake time, not the endpoint alone, says it came.
                shaken = (
                    seen.endpoints.get(key)
                    if seen is not None
                    and (walk.aim is not None or walk.peer.listen)
                    and seen.handshakes.get(key, 0) > 0
                    else None
                )
                if shaken is not None and self._narrow_dial_in(walk, shaken):
                    # the dial-in was too narrow and the walk moved to the relay: a
                    # packet still coming in direct (WireGuard follows it there) is
                    # not the relay answering, and is not taken as the path
                    shaken = None
                ping = self._ping(session, walk) if shaken is not None else None
                if ping is not None and ping.narrow:
                    assert shaken is not None
                    self._spend(session, walk, ping, shaken)
                    changed = True
                elif (
                    shaken is not None
                    and (not walk.narrowed or (ping is not None and ping.full))
                    and (
                        # a listen peer only on a ping that came back over the path
                        # it is reported on, never on a handshake alone
                        not walk.peer.listen
                        or ping is not None
                        or walk.peer.tunnel_host is None
                    )
                ):
                    walk.held = shaken
                    walk.result = self._confirmed(walk, shaken)
                    if ping is not None and ping.rtt_ms is not None:
                        walk.rtt_us = min(
                            round(ping.rtt_ms * 1000), sessionwire.MAX_RTT_US
                        )
                    changed = True
                elif (
                    not walk.peer.listen
                    and (
                        walk.aim is None
                        or (not walk.relayed and now - walk.since >= walk.attempt)
                    )
                ) or (
                    walk.peer.listen
                    and walk.peer.relay is not None
                    and not walk.relayed
                    and now - walk.since >= walk.attempt
                ):
                    # Neither a handshake nor a ping came back from the aim, so it has
                    # had its time: the walk moves to the next candidate, and then to
                    # the peer's relay. A listen peer has no candidate: it moves to its
                    # relay once it has not dialled in for its time, and without one
                    # it is waited for until the deadline.
                    self._next_aim(walk)
                    walk.since = self._clock()
                    changed = True
            if now >= deadline:
                for walk in walks:
                    if walk.result is None:
                        walk.aim = None
                        walk.result = sessionwire.PeerPath(
                            rig_id=walk.peer.rig_id, path="none"
                        )
                changed = True
            elif all(w.result is not None for w in walks if w.peer.ring is None):
                # Every peer the session needs has settled: a ring peer still
                # walking is given up on now, so it never holds the session up.
                for walk in walks:
                    if walk.result is None:
                        walk.aim = None
                        walk.result = sessionwire.PeerPath(
                            rig_id=walk.peer.rig_id, path="none"
                        )
                        walk.why = "the peers the session needs settled first"
                        changed = True
            if changed:
                self._aim(session, walks)
            if all(w.result is not None for w in walks):
                break
            if self._pause(session):
                return
        self._report(session, walks)

    def _birthday(
        self, session: _Session, walk: _Walk, candidate: tunnel.Candidate
    ) -> None:
        """Run the birthday dance for one candidate: the symmetric side bursts
        at the peer's stable endpoint, the non-symmetric side probes a bounded
        range of the symmetric side's public address. The tunnel keeps accepting
        the peer's handshake from that host whatever port it comes back on."""
        session.host.birthday(
            session.tunnel_name,
            session.listen_port,
            str(candidate.host),
            candidate.port,
            candidate.ports,
            burst=candidate.endpoint.kind == hubwire.BIRTHDAY_BURST_KIND,
        )

    def _next_aim(self, walk: _Walk) -> None:
        """Aim the tunnel at this peer's next candidate, or at its relay, or at nothing.

        The candidate after the one aimed at is taken; once the candidates are used up
        the peer's relay is bound and aimed at, and when there is no relay or the bind
        fails the peer is reported with no path at all.
        """
        walk.moved = True
        candidates = walk.peer.candidates
        if walk.aim is not None and not walk.relayed:
            walk.step += 1  # the aim that was tried is done with
        if not walk.relayed and walk.step < len(candidates):
            found = candidates[walk.step]
            walk.aim = (str(found.host), found.port)
            walk.birthday_sent = False
            return
        relay = walk.peer.relay
        if relay is not None and not walk.relayed:
            walk.relayed = True
            bound = self.machine.bind_relay(relay.grant)
            if bound is not None and 1 <= bound <= sessionwire.MAX_PORT:
                walk.aim = (str(relay.host), bound)
                return
        walk.aim = None
        if walk.peer.listen and not walk.narrowed:
            # it may still dial in: it is waited for until the deadline
            return
        walk.result = sessionwire.PeerPath(rig_id=walk.peer.rig_id, path="none")

    def _ping(self, session: _Session, walk: _Walk) -> pooled.PingSeen | None:
        """Ping this peer's tunnel address from inside the tunnel container.

        What the ping read: its round trip on the small packets, and whether a
        full-size packet got through. ``None`` when the peer has no tunnel address or
        the ping could not be run.
        """
        host = walk.peer.tunnel_host
        if host is None:
            return None
        try:
            return session.host.ping(session.tunnel_name, str(host))
        except pooled.PoolError:
            return None

    def _spend(
        self,
        session: _Session,
        walk: _Walk,
        ping: pooled.PingSeen,
        shaken: tuple[str, int],
    ) -> None:
        """Give up on an endpoint that answered small pings but lost the full-size ones.

        The path's MTU is too small for the tunnel, so the walk moves on — to the next
        candidate or the relay, or, for the relay, to no path (a listen peer,
        measured at `shaken`, the endpoint its handshake came from, where
        WireGuard sends: :meth:`_spend_listen`) — and the reason is kept for the
        log and for the refusal the hub is sent.
        """
        if walk.peer.listen:
            # named by where the ping went: WireGuard sends to the endpoint
            host, port = shaken
            what = "its relay" if self._on_relay(walk, host) else "its dial-in"
        else:
            assert walk.aim is not None
            host, port = walk.aim
            what = "its relay" if walk.relayed else "a candidate"
        walk.why = (
            f"{what} answered a small ping and lost every full-size one "
            f"({ping.size} bytes of data): the path's MTU is too small for "
            "the tunnel"
        )
        self._log(
            f"session {session.id}: peer {walk.peer.rig_id} at {host}:{port}: "
            f"{walk.why}"
        )
        walk.narrowed = True
        if walk.peer.listen:
            self._spend_listen(walk, host)
        elif walk.relayed:
            walk.aim = None
            walk.result = sessionwire.PeerPath(rig_id=walk.peer.rig_id, path="none")
        else:
            self._next_aim(walk)
            walk.since = self._clock()
        # The walk ended with no path right after a narrow endpoint, so the report
        # refuses with ``path_too_narrow``, not with a plain no path.
        walk.too_narrow = walk.result is not None

    def _spend_listen(self, walk: _Walk, host: str) -> None:
        """Where a listen walk goes once the path at `host` proved too narrow:
        nowhere when that was its relay, or its dial-in with no relay to move
        to (or one that would not bind); to its relay when it is not on it
        yet; and when it already is, it stays there, the dial-in left out
        from now on (:meth:`_narrow_dial_in`)."""
        if self._on_relay(walk, host) or walk.peer.relay is None:
            walk.aim = None
            walk.result = sessionwire.PeerPath(rig_id=walk.peer.rig_id, path="none")
        elif not walk.relayed:
            self._next_aim(walk)
            walk.since = self._clock()
        elif walk.aim is None:
            walk.result = sessionwire.PeerPath(rig_id=walk.peer.rig_id, path="none")

    @staticmethod
    def _on_relay(walk: _Walk, host: str) -> bool:
        """Whether this walk is on its relay and `host` is the relay's."""
        relay = walk.peer.relay
        return walk.relayed and relay is not None and host == str(relay.host)

    def _narrow_dial_in(self, walk: _Walk, shaken: tuple[str, int]) -> bool:
        """Whether `shaken` is a listen peer's too-narrow dial-in heard again
        after its walk moved to the relay: anywhere but the relay."""
        return (
            walk.peer.listen
            and walk.narrowed
            and walk.relayed
            and walk.peer.relay is not None
            and not self._on_relay(walk, shaken[0])
        )

    def _confirmed(
        self, walk: _Walk, endpoint: tuple[str, int]
    ) -> sessionwire.PeerPath:
        """The path a handshake from this endpoint reports.

        An endpoint that answered on the peer's relay is a relay path; any other is
        direct and takes its kind and its path from the candidate it was planned as,
        so an address no candidate named is reported as reflexive and direct.
        A listen peer that answered anywhere but its relay dialled in, and is
        reported on :data:`mcgyvr.hubwire.TUNNEL_INBOUND_PATH` at the address
        its handshake came from: a LAN one as ``lan``, any other as
        ``reflexive``.
        """
        host, port = endpoint
        relay = walk.peer.relay
        if walk.peer.listen and not self._on_relay(walk, host):
            came_from = sessionwire._ipv4(host)
            return sessionwire.PeerPath(
                rig_id=walk.peer.rig_id,
                path=hubwire.TUNNEL_INBOUND_PATH,
                endpoint=sessionwire.Endpoint(
                    host=host,
                    port=port,
                    kind="lan"
                    if came_from is not None and tunnel.is_lan(came_from)
                    else "reflexive",
                ),
            )
        if walk.relayed and relay is not None and host == str(relay.host):
            kind, path = "relay", "relay"
        else:
            kind, path = "reflexive", "direct"
            for found in walk.peer.candidates:
                if str(found.host) == host:
                    kind, path = found.endpoint.kind, found.path
                    break
        return sessionwire.PeerPath(
            rig_id=walk.peer.rig_id,
            path=path,
            endpoint=sessionwire.Endpoint(host=host, port=port, kind=kind),
        )

    def _aim(self, session: _Session, walks: Sequence[_Walk]) -> None:
        """Aim the tunnel: write the routing rules and peer endpoints of every walk.

        A walk that found an endpoint keeps the tunnel aimed at it exactly, so the
        peer's traffic keeps coming back the way it worked; a walk still looking gets
        a rule for the address aimed at, and the peer's endpoint is moved to it, which
        is what makes the tunnel try a new candidate. A listen peer is not aimed
        (the tunnel follows it to wherever it dials in from) until its walk
        moves to its relay, so until then it is left out, and a tunnel of such
        peers alone is not aimed at all.
        """
        aims = []
        for walk in walks:
            if walk.peer.listen and not walk.relayed:
                continue
            key = walk.peer.public_key
            if walk.held is not None:
                host, port = walk.held
                aims.append(Aim(key, host, port, exact=True, moved=False))
            elif walk.aim is not None:
                host, port = walk.aim
                aims.append(Aim(key, host, port, exact=False, moved=walk.moved))
            else:
                aims.append(Aim(key, None, 0, exact=False, moved=False))
            walk.moved = False
        if aims:
            session.host.aim(session.tunnel_name, session.listen_port, aims)

    def _report(self, session: _Session, walks: Sequence[_Walk]) -> None:
        """Settle the walk: report the paths found, or fail the session with no path.

        A session with a path to every peer moves to ``tunnel_up``, and the waiting
        ``tunnel_up`` frames are answered with the paths, followed by one frame of
        round trips for the peers that have them (never a ring peer's: the hub would
        record it as a link it plans on). A peer given up on only because its
        endpoint answered small pings alone refuses those frames with
        ``path_too_narrow`` and the reason, and any other lost peer fails the session
        as ``no_path``.
        """
        paths = []
        samples = []
        for walk in walks:
            result = walk.result
            assert result is not None
            rtt = walk.rtt_us
            if result.path != "none" and rtt is not None:
                result = sessionwire.PeerPath(
                    rig_id=result.rig_id,
                    path=result.path,
                    endpoint=result.endpoint,
                    rtt_us=rtt,
                )
                if walk.peer.ring is None:
                    # A ring peer's round trip is no link the hub plans on.
                    samples.append((walk.peer.rig_id, rtt))
            paths.append(result)
        assert session.plan is not None
        for rig_id in session.plan.unreached:
            # A ring peer with nothing this rig may aim at was never configured.
            paths.append(sessionwire.PeerPath(rig_id=rig_id, path="none"))
        gone = [w for w, p in zip(walks, paths, strict=False) if p.path == "none"]
        ring_lost = [w.peer.rig_id for w in gone if w.peer.ring is not None]
        ring_lost += session.plan.unreached
        if ring_lost:
            self._log(
                f"session {session.id}: no ring link to {', '.join(ring_lost)}; "
                "the head carries what would go over it"
            )
        lost = [w.peer.rig_id for w in gone if w.peer.ring is None]
        narrow = next(
            (w for w in walks if w.too_narrow and w.peer.rig_id in lost), None
        )
        if not lost:
            # Every peer has a path, so the session's tunnel is up.
            self._move(session, "tunnel_up")
        with self._lock:
            session.report = tuple(paths)
            waiting, session.reported_to = session.reported_to, []
        for re in waiting:
            if narrow is not None:
                self._say(
                    sessionwire.refusal(re, SessionCode.PATH_TOO_NARROW, narrow.why)
                )
                continue
            self._say(sessionwire.tunnel_report(re, session_id=session.id, peers=paths))
        if samples:
            self._say(sessionwire.peer_rtt(samples[: sessionwire.MAX_RTT_SAMPLES]))
        if narrow is not None:
            raise _FailureError(
                SessionCode.PATH_TOO_NARROW,
                f"no path to peer {narrow.peer.rig_id} carries a full-size "
                f"packet: {narrow.why}",
            )
        if lost:
            why = next(
                (f"; {w.why}" for w in walks if w.peer.rig_id == lost[0] and w.why),
                "",
            )
            raise _FailureError(
                SessionCode.NO_PATH,
                f"no path reached peer {lost[0]}: no candidate answered and no "
                f"relay carried it{why}",
            )

    def _cache(self, session: _Session) -> Path | None:
        """The tensor cache folder to mount in this session's containers, or ``None``.

        The cache is mounted only when the setup shares it and the machine has that
        folder, and only by one session at a time: a session that asks while another
        holds it starts without a cache. A folder the ledger does not vouch for is not
        mounted until a background check has run, so a head never loads a file that
        changed under it.
        """
        folder = self.machine.cache_dir
        if not session.sharing.cache or folder is None:
            return None
        with self._lock:
            if self._cache_holder is not session:
                if self._cache_holder is not None or self._cache_check is not None:
                    return None
                if not self._cache_ledger.trusted(folder):
                    self._check_cache(folder, session.sharing.cache_max_mb)
                    return None
                self._cache_holder = session
                session.cache_before = self._cache_ledger.names()
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        return folder

    def _check_cache(
        self,
        folder: Path,
        max_mb: int,
        stored: tuple[str, frozenset[str]] | None = None,
    ) -> None:
        """Check the tensor cache folder off this thread, then trim it.

        One check runs at a time, and ``_cache_stop`` ends it when the agent closes.
        The check hashes the files the ledger does not know and removes what the
        ledger says changed or what is not a cache entry; the folder is then trimmed
        to ``max_mb``. ``stored`` is the digest of the model a session that gave the
        cache back loaded, with the names the folder held when it took the cache:
        each file the ledger now vouches for beyond those is recorded under that
        digest. The record then forgets each model with a file gone, and what a
        hello reports is read again from it.
        """
        if self._cache_check is not None or self._closed:
            return

        def run() -> None:
            try:
                with contextlib.suppress(OSError):
                    if folder.is_dir():
                        self._cache_ledger.check(folder, self._cache_stop)
                        if not self._cache_stop.is_set():
                            trim_cache(folder, max_mb)
                            self._record_cache(folder, stored)
            finally:
                with self._lock:
                    self._cache_check = None

        self._cache_check = threading.Thread(
            target=run, name="mcgyvr-cache-check", daemon=True
        )
        self._cache_check.start()

    def _record_cache(
        self, folder: Path, stored: tuple[str, frozenset[str]] | None
    ) -> None:
        """Bring the record up to the folder a check just left (``_check_cache``)."""
        vouched = self._cache_ledger.vouched(folder)
        if stored is not None:
            digest, before = stored
            self._cache_record.stored(digest, vouched - before)
        self._cache_record.settle(vouched)
        digests = self._cache_record.digests(vouched)
        with self._lock:
            self._weight_cache = digests

    def _do_worker(self, session: _Session) -> None:
        share = session.sharing
        build = session.build
        image = build.image if build is not None else share.image
        binary = (
            build.worker_binary
            if build is not None and build.worker_binary
            else share.worker_binary
        )
        assert session.plan is not None and image is not None
        self._move(session, "starting")
        own = str(session.plan.address.ip)
        # A ring peer counts only once its walk found a path: it may dial the
        # ports it is named to accept, and this rig may dial the ports it names.
        came_up = {p.rig_id for p in session.report or () if p.path != "none"}
        dials = [
            word
            for peer in session.plan.peers
            if peer.ring is not None
            and peer.rig_id in came_up
            and peer.tunnel_host is not None
            for port in peer.ring.dial_ports
            for word in (str(peer.tunnel_host), str(port))
        ]
        cache = self._cache(session)
        names: dict[tuple[int, int, int], str] = {}
        for worker in session.workers:
            _, gpu, port = worker
            name = pooled.container_name(session.id, f"worker-{gpu}")
            names[worker] = name
            session.host.remove([name])
            session.containers.append(name)
            session.host.start_worker(
                pooled.WorkerSpec(
                    session_id=session.id,
                    image=image,
                    binary=binary,
                    gpu=gpu,
                    bind=own,
                    port=port,
                    cache_dir=cache,
                    memory_mb=share.container_mb(),
                )
            )
            nets = [str(net) for net in session.plan.peer_nets(port, came_up)]
            session.host.open_worker(session.tunnel_name, own, port, nets)
        if dials:
            session.host.open_ring(session.tunnel_name, own, dials)
        waiting = set(session.workers)
        deadline = self._clock() + self.timing.start_s
        while waiting:
            for worker in sorted(waiting):
                name = names[worker]
                if session.host.state(name) != "running":
                    raise _FailureError(
                        SessionCode.START_FAILED,
                        f"the worker on card {worker[0]} ended while starting",
                        session.host.logs(name, LOG_LINES),
                    )
                if session.host.listening(session.tunnel_name, own, worker[2]):
                    waiting.discard(worker)
            if not waiting:
                break
            if self._clock() > deadline:
                worker = min(waiting)
                raise _FailureError(
                    SessionCode.START_FAILED,
                    f"the worker on card {worker[0]} did not listen in time",
                    session.host.logs(names[worker], LOG_LINES),
                )
            if self._pause(session):
                return
        self._move(session, "ready")
        self._say(self._status(session, None))

    def _digest(self, session: _Session, path: Path) -> str | None:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            while chunk := handle.read(DIGEST_CHUNK):
                if session.stopping.is_set():
                    return None
                digest.update(chunk)
                self._renew(session)
        return f"sha256:{digest.hexdigest()}"

    def _do_head(self, session: _Session) -> None:
        assert (
            session.head is not None
            and session.hello is not None
            and session.head_asked is not None
            and session.api_port is not None
        )
        self._move(session, "starting")
        wanted = session.head_asked.digest
        if wanted is not None and session.head_file is not None:
            found = self._digest(session, session.head_file)
            if found is None:
                return
            if found != wanted:
                raise _FailureError(
                    SessionCode.MODEL_MISSING,
                    "model: this rig's file is not the one the digest names",
                )
        pairs = [part for host, port in session.rpc for part in (host, str(port))]
        # The address the head binds: the session's tunnel address when it has one, else
        # the tunnel container's own, for a head whose devices are all local.
        own = (
            session.plan.address.ip
            if session.plan is not None
            else ipaddress.IPv4Interface(session.hello.address).ip
        )
        session.host.open_head(
            session.tunnel_name, str(own), session.hello.gateway, pairs
        )
        if session.output is not None and not self._start_output(
            session, session.output
        ):
            return
        name = pooled.container_name(session.id, "head")
        session.host.remove([name])
        session.containers.append(name)
        session.host.start_head(session.head)
        self._move(session, "loading")
        self._say(self._status(session, None))
        started = self._clock()
        deadline = started + self.timing.load_s
        how = "ended"
        try:
            while True:
                if session.host.state(name) != "running":
                    raise _FailureError(
                        SessionCode.START_FAILED,
                        "the head ended while loading",
                        session.host.logs(name, LOG_LINES),
                    )
                self._output_runs(session, "while the head loaded")
                self._watch(session)
                key = session.head.api_key if session.head else None
                if self.machine.head_health(session.api_port, key) == "ok":
                    how = "was done"
                    break
                self._moving(session)
                if self._clock() > deadline:
                    raise _FailureError(
                        SessionCode.START_FAILED,
                        "the head did not load in time",
                        session.host.logs(name, LOG_LINES),
                    )
                if self._pause(session):
                    return
        finally:
            self._loaded(session, started, how)
        if session.head.waves is not None:
            self._waves_on(session, name, session.head.waves)
        self._warm(session, name)
        if session.stopping.is_set():
            return
        self._move(session, "ready")
        self._say(self._status(session, None))

    def _start_output(self, session: _Session, spec: pooled.OutputSpec) -> bool:
        """Start a hub head's output worker and wait for it to listen on the
        tunnel namespace's loopback; False when the session was asked to
        stop meanwhile. It is one of the session's containers from here on,
        so it is watched and torn down with the session as each one is."""
        name = pooled.container_name(session.id, pooled.OUTPUT_PART)
        session.host.remove([name])
        session.containers.append(name)
        session.host.start_output(spec)
        deadline = self._clock() + self.timing.start_s
        while True:
            if session.host.state(name) != "running":
                raise _FailureError(
                    SessionCode.START_FAILED,
                    "the output worker ended while starting",
                    session.host.logs(name, LOG_LINES),
                )
            if session.host.listening(
                session.tunnel_name, pooled.LOOPBACK, pooled.OUTPUT_PORT
            ):
                return True
            if self._clock() > deadline:
                raise _FailureError(
                    SessionCode.START_FAILED,
                    "the output worker did not listen in time",
                    session.host.logs(name, LOG_LINES),
                )
            if self._pause(session):
                return False

    def _output_runs(self, session: _Session, when: str) -> None:
        """Fail the start when a hub head's output worker ended ``when``."""
        if session.output is None:
            return
        name = pooled.container_name(session.id, pooled.OUTPUT_PART)
        if session.host.state(name) != "running":
            raise _FailureError(
                SessionCode.START_FAILED,
                f"the output worker ended {when}",
                session.host.logs(name, LOG_LINES),
            )

    def _waves_on(self, session: _Session, name: str, waves: int) -> None:
        """Fail the start unless the head runs its slots in the ``waves`` it
        was asked for, with waves that overlap.

        A fork head prints :data:`WAVES_ON` with the count it took while it
        loads, before it answers ``/health``; it turns waves off without
        failing when its build or its slots do not allow them, and then prints
        no such line. A count other than the one asked, no line, or the
        :data:`WAVES_SERIAL` warning fails the start, so a session asked for
        waves never runs without them."""
        said = session.host.logs(name, HUB_HEAD_LOG_LINES)
        took = [
            int(words[0])
            for line in said.splitlines()
            if WAVES_ON in line
            and (words := line.split(WAVES_ON, 1)[1].split())
            and words[0].isdigit()
            and words[1:3] == ["disjoint-slot", "waves"]
        ]
        if not took:
            why = f"the head did not turn on the {waves} waves it was asked for"
        elif took[-1] != waves:
            why = f"the head runs {took[-1]} waves, not the {waves} it was asked for"
        elif WAVES_SERIAL in said:
            why = (
                "the head's waves do not overlap: a local device takes its "
                "input from an rpc device"
            )
        else:
            return
        raise _FailureError(
            SessionCode.START_FAILED,
            f"waves: {why}",
            session.host.logs(name, LOG_LINES),
        )

    def _teardown(self, session: _Session) -> None:
        # The containers are removed newest first, so a head goes before its tunnel.
        # The list is deduplicated, since a container may be named twice.
        names = list(dict.fromkeys(reversed(session.containers)))
        for _ in range(TEARDOWN_ROUNDS):
            with contextlib.suppress(pooled.PoolError):
                names += [
                    o.name for o in session.host.owned() if o.session_id == session.id
                ]
            names = list(dict.fromkeys(names))
            if not names:
                break
            session.host.remove(names)
            names = []
        # The session holds nothing from now: its port rests from this moment, the
        # tensor cache is free for the next session if this one held it, and the hooks
        # are told the session ended.
        with self._lock:
            session.released = True
            self._port_left[session.listen_port] = self._clock()
            if self._cache_holder is session:
                self._cache_holder = None
                asked = session.workers_asked
                stored = (
                    None
                    if asked is None
                    or asked.digest is None
                    or session.cache_before is None
                    else (asked.digest, session.cache_before)
                )
                session.cache_before = None
                if self.machine.cache_dir is not None:
                    self._check_cache(
                        self.machine.cache_dir, session.sharing.cache_max_mb, stored
                    )
        for hook in self._ended_hooks:
            with contextlib.suppress(Exception):
                hook(session.id)

    def _fail(self, session: _Session, failure: _FailureError) -> None:
        with self._lock:
            if session.state not in LIVE:
                return
            session.error_code = failure.code
            # The excerpt goes to the other members of the session, so the real
            # cleaners run first — host paths and credentials must not reach
            # another user (redact.py's own rule) — and only then the wire's
            # printable-and-capped shaping.
            cleaned = redact.scrub_paths(
                redact.scrub(f"{failure.message}\n{failure.excerpt}".strip())
            )
            session.log_excerpt = sessionwire.printable_tail(cleaned)
            session.state = "failed"
        self._teardown(session)
        self._say(self._status(session, None))

    def _end(self, session: _Session) -> None:
        self._teardown(session)
        with self._lock:
            session.state = "stopped"
        self._say(self._status(session, None))


def register(dispatcher: commands.Dispatcher, sessions: Sessions) -> None:
    """Register the session handlers, so the hub's frames reach this ``Sessions``."""
    dispatcher.register(
        "session_prepare", lambda envelope, _: sessions.prepare(envelope)
    )
    dispatcher.register("tunnel_up", lambda envelope, _: sessions.tunnel_up(envelope))
    dispatcher.register(
        "worker_start", lambda envelope, _: sessions.worker_start(envelope)
    )
    dispatcher.register("head_start", lambda envelope, _: sessions.head_start(envelope))
    dispatcher.register("session_query", lambda envelope, _: sessions.query(envelope))
    dispatcher.register("session_stop", lambda envelope, _: sessions.stop(envelope))


def endpoint_hosts(
    share: sharing_module.Sharing,
    interfaces: Callable[[], tuple[tuple[str, ipaddress.IPv4Interface], ...]],
) -> tuple[str, ...]:
    """The hosts this rig is reached on, cut to what the wire carries.

    The endpoints the setup names when it names any, else every LAN address of this
    host.
    """
    hosts = share.endpoints or tuple(str(h) for h in tunnel.lan_hosts(interfaces()))
    return hosts[: protocol.MAX_ENDPOINTS]


def endpoint_kind(host: str) -> str:
    """``lan`` for an address on a private network, ``public`` for anything else."""
    found = sessionwire._ipv4(host)
    return "lan" if found is not None and tunnel.is_lan(found) else "public"


@dataclass(frozen=True, kw_only=True)
class RigBuild:
    """A build this rig can start for a session: as its hello names it
    (``wire``), and what runs it. A container rig runs ``image`` with
    ``head_binary`` and ``worker_binary``; a native rig runs ``pin``'s
    archives (``image`` None)."""

    wire: hubwire.Runtime
    pin: llamacpp.Pin | None
    image: str | None = None
    head_binary: str | None = None
    worker_binary: str | None = None


def _wire(pin: llamacpp.Pin) -> hubwire.Runtime:
    major, minor = pin.rpc_proto
    return hubwire.Runtime(
        id=pin.id,
        runtime=pin.runtime,
        rpc_proto=hubwire.RpcProto(major=major, minor=minor),
        ring=pin.ring,
    )


def _digest(image: str) -> str | None:
    """The ``sha256:<hex>`` an image reference pins, or None for a tag."""
    _, at, digest = image.rpartition("@")
    return digest if at and hubwire.DIGEST.fullmatch(digest) else None


def ring_image_fault(share: sharing_module.Sharing) -> str | None:
    """Why a container rig does not offer the ring build, or None when it does:
    the ring pin must be filled in with its image and programs, and the owner's
    ``ring_image`` must pin that image's digest."""
    pin = llamacpp.RING
    if pin is None or pin.image is None or not (pin.head_binary and pin.worker_binary):
        return "no ring build is pinned for container rigs"
    if _digest(pin.image) is None:
        return f"the ring pin's image {pin.image} is not pinned by its digest"
    if share.ring_image is None:
        return "the owner names no ring_image"
    if _digest(share.ring_image) != _digest(pin.image):
        return (
            f"ring_image {share.ring_image} is not the pinned ring build "
            f"{pin.runtime} (its image is {pin.image}): name it by that digest"
        )
    return None


#: How long a pin found to have no archive here is not asked again: the
#: asking reads the NVIDIA driver (``nvidia-smi``), and a driver installed
#: later may change the answer.
NATIVE_PIN_RETRY_S = 300.0
#: The pins found to have an archive here (a yes is kept for the agent's life),
#: and when each pin found to have none was asked.
_PINS_HERE: set[llamacpp.Pin] = set()
_PINS_NOT_HERE: dict[llamacpp.Pin, float] = {}


def native_pin_here(pin: llamacpp.Pin) -> bool:
    """Whether ``pin`` has an archive for this machine's system, architecture
    and the backend the upstream build runs on; nothing is fetched."""
    from mcgyvr.serving import native

    if pin in _PINS_HERE:
        return True
    asked = _PINS_NOT_HERE.get(pin)
    if asked is not None and time.monotonic() - asked < NATIVE_PIN_RETRY_S:
        return False
    try:
        native.pick(pin)
    except native.NativeError:
        _PINS_NOT_HERE[pin] = time.monotonic()
        return False
    _PINS_NOT_HERE.pop(pin, None)
    _PINS_HERE.add(pin)
    return True


def rig_builds(share: sharing_module.Sharing) -> tuple[RigBuild, ...]:
    """The builds this rig offers, its default first, or none.

    A rig offers builds only when one of them is the ring build
    (:data:`mcgyvr.serving.llamacpp.RING`): with the ring pin empty, or a
    rig that cannot run it, it offers none and its hello is the one it always
    sent. A native rig offers the upstream pin and the ring build when the
    ring pin has an archive for it (:func:`native_pin_here`). A container rig
    offers the build its ``image`` runs (the upstream pin's when it is that
    pin's image, else the owner's own, whose protocol it does not know) and
    the ring build when ``ring_image`` names it (:func:`ring_image_fault`);
    an ``image`` that pins the ring pin's digest is the ring build alone.
    """
    pin = llamacpp.RING
    if pin is None:
        return ()
    if share.native_here():
        if not native_pin_here(pin):
            return ()
        return (
            RigBuild(wire=_wire(llamacpp.UPSTREAM), pin=llamacpp.UPSTREAM),
            RigBuild(wire=_wire(pin), pin=pin),
        )
    if share.image is None:
        return ()
    if pin.image is not None and pin.head_binary and pin.worker_binary:
        digest = _digest(share.image)
        if digest is not None and digest == _digest(pin.image):
            return (_ring_in(pin, share.image),)
    if ring_image_fault(share) is not None or share.ring_image is None:
        return ()
    upstream = share.image == llamacpp.IMAGE
    default = RigBuild(
        wire=(
            _wire(llamacpp.UPSTREAM)
            if upstream
            else hubwire.Runtime(id=llamacpp.IMAGE_ID, runtime=share.image)
        ),
        pin=llamacpp.UPSTREAM if upstream else None,
        image=share.image,
        head_binary=share.head_binary,
        worker_binary=share.worker_binary,
    )
    return (default, _ring_in(pin, share.ring_image))


def _ring_in(pin: llamacpp.Pin, image: str) -> RigBuild:
    """The ring build run in a container of ``image``, with its pin's programs."""
    return RigBuild(
        wire=_wire(pin),
        pin=pin,
        image=image,
        head_binary=pin.head_binary,
        worker_binary=pin.worker_binary,
    )


def chosen_build(
    share: sharing_module.Sharing, runtime_id: str | None
) -> RigBuild | str | None:
    """The build a start names (``runtime_id``), its default when it names
    none, None on a rig that offers no builds; or why it is no build this rig
    offers, for the refusal."""
    builds = rig_builds(share)
    if runtime_id is None:
        return builds[0] if builds else None
    for build in builds:
        if build.wire.id == runtime_id:
            return build
    why = f"{hubwire.RUNTIME_ID_FIELD}: {runtime_id} is no build this rig offers"
    if runtime_id == llamacpp.RING_ID and not share.native_here():
        fault = ring_image_fault(share)
        if fault is not None:
            why += f" ({fault})"
    return why


def named_features(
    share: sharing_module.Sharing, builds: Sequence[RigBuild]
) -> tuple[str, ...]:
    """The features a rig that lends something names in its offer, given the
    builds it offers (:func:`rig_builds`): :data:`NATIVE_FEATURES` on a native
    rig, else :data:`FEATURES`, either without ``port_map`` unless the owner
    allowed the port forward; then ``ring_peers`` when the owner turned the
    ring links on on a rig that is not native, ``runtime_select`` when it
    offers builds, and ``hub_head`` when the owner gave that consent on a rig
    that can head for the hub (:func:`takes_hub_head`). The frames it reads by
    its features read these."""
    native = share.native_here()
    return (
        tuple(
            name
            for name in (NATIVE_FEATURES if native else FEATURES)
            if name != PORT_MAP_FEATURE or share.port_forward
        )
        + ((RING_PEERS_FEATURE,) if share.ring_links and not native else ())
        + ((RUNTIME_SELECT_FEATURE,) if builds else ())
        + ((HUB_HEAD_FEATURE,) if takes_hub_head(share, builds) else ())
    )


def hub_head_build(build: RigBuild) -> bool:
    """Whether a build can run a hub head: a pinned build whose llama-server
    takes ``--output-dev`` and runs its slots in waves
    (:attr:`mcgyvr.serving.llamacpp.Pin.hub_head`), in a container (its
    output worker is one, in the session's tunnel namespace)."""
    return build.pin is not None and build.pin.hub_head and build.image is not None


def takes_hub_head(share: sharing_module.Sharing, builds: Sequence[RigBuild]) -> bool:
    """Whether this rig names :data:`HUB_HEAD_FEATURE`: its owner gave the
    ``hub_head`` consent, it offers the head role in containers, and one of
    the builds it offers (:func:`rig_builds`) can run a hub head
    (:func:`hub_head_build`)."""
    return (
        share.hub_head
        and not share.native_here()
        and "head" in share.offered_roles()
        and any(hub_head_build(build) for build in builds)
    )


def offer(
    share: sharing_module.Sharing,
    held: inventory.Inventory,
    hosts: Sequence[str],
    running: tuple[str, ...],
    report: hardware.Report,
    cached: Sequence[str] = (),
) -> protocol.Offer:
    """The offer this rig answers a probe with: what it lends and where to reach it.

    The roles are those its sessions run in on the machine `report` reads
    (:meth:`mcgyvr.rig.sharing.Sharing.session_roles`: the head alone for a
    rig that lends no card). A setup that lends nothing has no roles, no
    runtime, no models and no endpoints, yet still names ``HITCHHIKE_FEATURE``,
    since it may advertise the units it shares. Models are offered only to a
    rig that lends the head role. A native rig names the pinned llama.cpp build
    as its runtime, any other its image (informational: the hub does not read
    the runtime), and drops ``traversal`` (:data:`NATIVE_FEATURES`); a rig
    running the pinned build, natively or as its image, names the build's RPC
    protocol. ``port_map`` is named only when the owner allowed the port
    forward on this rig (``Sharing.port_forward``), and ``ring_peers`` only when
    the owner turned the ring links on (``Sharing.ring_links``) on a rig that is
    not native. The builds it can start (:func:`rig_builds`) are named, with
    ``runtime_select``, only when one is the ring build; ``rpc_proto`` is then
    its default build's. ``cached`` are the digests of
    the models the tensor cache holds (:meth:`Sessions.weight_cache`), newest
    last: the newest ``MAX_MODELS`` of them are offered as ``weight_cache`` by a
    rig that lends the worker role and shares its cache with its workers.
    """
    roles = share.session_roles(report)
    if not roles:
        return protocol.Offer(
            roles=(),
            runtime=None,
            endpoints=(),
            models=(),
            sessions=running,
            features=(HITCHHIKE_FEATURE,),
        )
    native = share.native_here()
    pinned = native or share.image == llamacpp.IMAGE
    builds = rig_builds(share)
    return protocol.Offer(
        roles=roles,
        runtime=llamacpp.RUNTIME if native else share.image,
        endpoints=tuple(
            (host, share.listen_port, endpoint_kind(host)) for host in hosts
        ),
        models=held.models if "head" in roles else (),
        sessions=running,
        features=named_features(share, builds),
        rpc_proto=(
            builds[0].wire.rpc_proto if builds else PINNED_RPC_PROTO if pinned else None
        ),
        runtimes=tuple(build.wire for build in builds),
        weight_cache=(
            tuple(cached)[-protocol.MAX_MODELS :]
            if "worker" in roles and share.cache
            else ()
        ),
    )
