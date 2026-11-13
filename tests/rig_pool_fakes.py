"""Fakes for the rig agent's session tests: a daemon, a machine, and an outbox.

:class:`FakeDocker` stands where :class:`mcgyvr.rig.pooled.Pool` stands:
it records every call, keeps the containers a session started (by name, with
their labels), and answers the way a daemon would, with the knobs a test
turns (a tunnel that never says it is ready, a worker that exits, a port that
never listens). :func:`machine` is an invented machine of two cards of the
lent vendor and one of another, with one model on disk. Nothing here reaches
a daemon, a card, or the network.
"""

from __future__ import annotations

import itertools
import json
import os
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tests import rig_schema

KEY = "A" * 42 + "Q="
PEER_KEY = "B" * 42 + "g="
BRIDGE = "203.0.113.2/24"
GATEWAY = "203.0.113.1"
LAN_ADDRESS = "192.0.2.10"
PEER_ADDRESS = "192.0.2.20"
TUNNEL = "198.51.100.0/24"
SELF = "198.51.100.2"
PEER = "198.51.100.1"
MODEL = "model-q5.gguf"


@dataclass
class Container:
    argv: list[str]
    labels: dict[str, str]
    state: str = "running"


@dataclass
class FakeDocker:
    """A daemon that keeps what was started, and the knobs a test turns."""

    containers: dict[str, Container] = field(default_factory=dict)
    #: Every container ever started, removed or not, in the order started.
    containers_ever: list[Container] = field(default_factory=list)
    calls: list[tuple[str, tuple[str, ...]]] = field(default_factory=list)
    scripts: list[tuple[str, str, tuple[str, ...]]] = field(default_factory=list)
    leases: int = 0
    #: Each lease renewed, by its container's name, in the order renewed.
    renewed: list[str] = field(default_factory=list)
    tunnel_ready: bool = True
    listening: bool = True
    exits_on_start: set[str] = field(default_factory=set)
    logs_said: str = "engine said: load failed\n"
    #: What a container whose part is named here says instead (a head that
    #: printed its wave line, say), by part.
    logs_of: dict[str, str] = field(default_factory=dict)
    fail_script: str | None = None
    peer_silent: bool = False
    transfer_said: str | None = None
    peer_rx: int = 0
    #: The bytes the tunnel has sent the peer: a test raises it as a load moves.
    peer_tx: int = 4096
    #: The endpoints a WireGuard handshake completes at (None: every one), and
    #: where WireGuard ends up when a peer's NAT moved the port.
    answering: set[tuple[str, int]] | None = None
    roams: dict[tuple[str, int], tuple[str, int]] = field(default_factory=dict)
    #: The endpoints whose path carries a small ping and loses a full-size one.
    narrow: set[tuple[str, int]] = field(default_factory=set)
    aims: dict[str, tuple[str, int]] = field(default_factory=dict)
    #: The listen peers that dial in, by key, and the endpoint each one's
    #: handshake comes from once the tunnel is up (a peer dials in only to a
    #: tunnel that has it, as a listen peer). Its endpoint shows from the
    #: first look, its handshake time only after ``dial_after`` looks, so a
    #: test sees a peer that dials in late, or an endpoint with no handshake.
    dials_in: dict[str, tuple[str, int]] = field(default_factory=dict)
    dial_after: int = 0
    #: The keys the tunnel script left as listen peers, and how often the peers
    #: were looked at (PEERS_SCRIPT runs).
    listen_keys: set[str] = field(default_factory=set)
    looks: int = 0
    #: Whether a ping goes where WireGuard would send it: the endpoint the peer
    #: was last heard from (``shaken``), as WireGuard roams to it, rather than
    #: where the tunnel was last pointed.
    ping_follows_endpoint: bool = False
    #: Where each peer is heard from on its next looks once it has been
    #: aimed, one entry a look (the last one stays): a peer still sending from
    #: where it was, which WireGuard roams the tunnel back to.
    heard_once_aimed: dict[str, list[tuple[str, int]]] = field(default_factory=dict)
    nets: dict[str, str] = field(default_factory=dict)
    shaken: dict[str, tuple[str, int]] = field(default_factory=dict)
    peers_said: str | None = None
    stun_said: str = "rtt 203.0.113.9 3478 1500\n"
    python: list[tuple[str, str, tuple[str, ...]]] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def ensure_tunnel_image(self) -> str:
        self.calls.append(("image", ()))
        return "mcgyvr-tunnel:test"

    def start(self, argv: Sequence[str]) -> None:
        argv = list(argv)
        name = argv[argv.index("--name") + 1]
        labels = {}
        for i, word in enumerate(argv[:-1]):
            if word == "--label":
                key, _, value = argv[i + 1].partition("=")
                labels[key] = value
        with self.lock:
            self.calls.append(("run", (name,)))
            part = labels.get("mcgyvr.pool.part", "")
            state = "exited" if part in self.exits_on_start else "running"
            self.containers[name] = Container(argv=argv, labels=labels, state=state)
            self.containers_ever.append(self.containers[name])

    def run_script(self, name: str, script: str, *args: str) -> str:
        from mcgyvr.rig import pooled, tunnel

        with self.lock:
            self.scripts.append((name, script, args))
        if self.fail_script is not None and script == getattr(pooled, self.fail_script):
            from mcgyvr.rig.pooled import PoolError

            raise PoolError("docker exec failed (1): nft said no")
        if script == pooled.PING_SCRIPT:
            return self._ping(args[0])
        if script == pooled.TUNNEL_SCRIPT:
            with self.lock:
                for at in range(2, len(args) - 4, 5):
                    self.nets[args[at]] = args[at + 4]
                    if args[at + 1] == tunnel.LISTEN_HOST:
                        self.listen_keys.add(args[at])
            self._aim(args[2:], 5, lambda a: True)
        if script == pooled.PATH_SCRIPT:
            self._aim(args[1:], 5, lambda a: a[4] == "1")
        if script == pooled.PEERS_SCRIPT:
            return self._peers()
        if script == pooled.TRANSFER_SCRIPT:
            if self.transfer_said is not None:
                return self.transfer_said
            with self.lock:
                if not self.peer_silent:
                    self.peer_rx += 148
                return f"{PEER_KEY}\t{self.peer_rx}\t{self.peer_tx}\n"
        return "ok\n"

    def _aim(self, args: Sequence[str], width: int, aims: Any) -> None:
        with self.lock:
            for at in range(0, len(args) - width + 1, width):
                one = args[at : at + width]
                if one[1] not in ("-", "listen") and aims(one):
                    aim = (one[1], int(one[2]))
                    if one[0] in self.shaken and self.aims.get(one[0]) != aim:
                        # WireGuard keeps its handshake and sends where it
                        # is pointed, whether or not anything answers there.
                        self.shaken[one[0]] = self.roams.get(aim, aim)
                    self.aims[one[0]] = aim

    def _ping(self, host: str) -> str:
        """What :data:`PING_SCRIPT` prints of the peer at tunnel address
        ``host``: nothing answers where no handshake would."""
        import ipaddress

        from mcgyvr.rig.pooled import PoolError

        with self.lock:
            aim = next(
                (
                    (self.shaken.get(key) if self.ping_follows_endpoint else None)
                    or self.aims.get(key, self.dials_in.get(key))
                    for key, nets in self.nets.items()
                    if any(
                        ipaddress.ip_address(host) in ipaddress.ip_network(net)
                        for net in nets.split(",")
                    )
                ),
                None,
            )
            if self.answering is not None and aim not in self.answering:
                raise PoolError("docker exec failed (1): ")
            if aim in self.narrow:
                return "0.512\nfull lost 1172\n"
            return "0.512\nfull ok 1172\n"

    def _peers(self) -> str:
        if self.peers_said is not None:
            return self.peers_said
        lines = ["now 1700000000"]
        with self.lock:
            self.looks += 1
            for key, heard in self.heard_once_aimed.items():
                if key in self.aims and heard:
                    self.shaken[key] = heard.pop(0) if len(heard) > 1 else heard[0]
            for key, aim in self.aims.items():
                if key not in self.shaken and (
                    self.answering is None or aim in self.answering
                ):
                    self.shaken[key] = self.roams.get(aim, aim)
            for key in self.aims:
                lines.append(
                    f"handshake {key}\t{1700000000 if key in self.shaken else 0}"
                )
                host, port = self.shaken.get(key, self.aims[key])
                lines.append(f"endpoint {key}\t{host}:{port}")
            for key, came_from in self.dials_in.items():
                if key in self.aims or key not in self.listen_keys:
                    continue
                # a listen peer, pointed nowhere: WireGuard knows where it is
                # from its initiation, and its handshake time once it completes
                if self.looks > self.dial_after:
                    self.shaken.setdefault(key, came_from)
                host, port = self.shaken.get(key, came_from)
                lines.append(
                    f"handshake {key}\t{1700000000 if key in self.shaken else 0}"
                )
                lines.append(f"endpoint {key}\t{host}:{port}")
        return "\n".join(lines) + "\n"

    def run_python(self, name: str, source: str, *args: str) -> str:
        with self.lock:
            self.python.append((name, "run", args))
        return self.stun_said

    def start_python(self, name: str, source: str, *args: str) -> None:
        with self.lock:
            self.python.append((name, "start", args))

    def try_script(self, name: str, script: str, *args: str) -> bool:
        with self.lock:
            self.scripts.append((name, script, args))
        return self.listening

    def renew_lease(self, name: str) -> bool:
        with self.lock:
            self.leases += 1
            self.renewed.append(name)
            return name in self.containers

    def renewals(self, name: str) -> int:
        """How many times the lease of ``name`` has been renewed so far."""
        with self.lock:
            return self.renewed.count(name)

    def logs(self, name: str, tail: int) -> str:
        if name.endswith("-tunnel"):
            if not self.tunnel_ready:
                return "starting\n"
            return f"public-key {KEY}\naddress {BRIDGE}\ngateway {GATEWAY}\nready\n"
        said = next(
            (text for part, text in self.logs_of.items() if name.endswith(f"-{part}")),
            self.logs_said,
        )
        # as `docker logs --tail`: the last `tail` lines alone
        return "".join(said.splitlines(keepends=True)[-tail:]) if tail > 0 else said

    def state(self, name: str) -> str | None:
        with self.lock:
            found = self.containers.get(name)
            return found.state if found else None

    def remove(self, names: Sequence[str]) -> None:
        with self.lock:
            self.calls.append(("rm", tuple(names)))
            for name in names:
                self.containers.pop(name, None)

    def owned(self) -> list[Any]:
        from mcgyvr.rig.pooled import Owned

        with self.lock:
            return [
                Owned(
                    name=name,
                    session_id=c.labels.get("mcgyvr.pool.session", ""),
                    agent_pid=int(c.labels.get("mcgyvr.pool.agent", "0") or 0),
                    running=c.state == "running",
                )
                for name, c in self.containers.items()
            ]

    def of_session(self, session_id: str) -> list[str]:
        with self.lock:
            return [
                name
                for name, c in self.containers.items()
                if c.labels.get("mcgyvr.pool.session") == session_id
            ]

    def runs(self) -> list[str]:
        return [args[0] for verb, args in self.calls if verb == "run"]


class Box:
    """An outbox that keeps every frame, each checked against the schema."""

    def __init__(self) -> None:
        self.frames: list[dict[str, Any]] = []
        self.lock = threading.Lock()
        self.open = True

    def put(self, frame: str | Callable[[], str], timeout: float | None = None) -> bool:
        # A frame made when it is sent (a relay's answer) is sent at once here.
        message = json.loads(frame if isinstance(frame, str) else frame())
        rig_schema.validate(message, rig_schema.load(), "#/$defs/AgentMessage")
        if not self.open:
            return False
        with self.lock:
            self.frames.append(message)
        return True

    def of_type(self, kind: str) -> list[dict[str, Any]]:
        with self.lock:
            return [f for f in self.frames if f["type"] == kind]


#: The logical cores the fake report's machine has.
REPORT_THREADS = 12


def report() -> Any:
    from mcgyvr.rig import hardware, protocol

    return hardware.Report(
        machine_id="rig-example",
        ram_total_mb=65536,
        ram_free_mb=60000,
        cards=(
            protocol.CardReport(
                index=0, name="Card A", vram_total_mb=8192, vram_free_mb=8000
            ),
            protocol.CardReport(
                index=1, name="Card A", vram_total_mb=8192, vram_free_mb=8000
            ),
            protocol.CardReport(
                index=2, name="Card B", vram_total_mb=4096, vram_free_mb=4000
            ),
        ),
        notes=(),
        sources=(("nvidia", 0), ("nvidia", 1), ("othervendor", 0)),
        # The cards as resources, as the reader names them beside its cards.
        resources=(
            *(
                {
                    "kind": "gpu",
                    "index": index,
                    "name": name,
                    "total_mb": total,
                    "free_mb": free,
                    "cores": None,
                    "bandwidth_gbps": None,
                    "bandwidth_figure": None,
                    "ddr": None,
                    "figure": "reading",
                    "backend": backend,
                }
                for index, name, total, free, backend in (
                    (0, "Card A", 8192, 8000, "cuda"),
                    (1, "Card A", 8192, 8000, "cuda"),
                    (2, "Card B", 4096, 4000, "vulkan"),
                )
            ),
            {
                "kind": "ram",
                "index": 0,
                "name": "host RAM",
                "total_mb": 65536,
                "free_mb": 60000,
                "cores": None,
                "bandwidth_gbps": None,
                "bandwidth_figure": None,
                "ddr": None,
                "figure": "reading",
                "backend": "cpu",
            },
            {
                "kind": "cpu",
                "index": 0,
                "name": "Example CPU",
                "total_mb": 0,
                "free_mb": None,
                "cores": REPORT_THREADS,
                "bandwidth_gbps": None,
                "bandwidth_figure": None,
                "ddr": None,
                "figure": "reading",
                "backend": "cpu",
            },
        ),
    )


def sharing(models: Path | None, **changes: Any) -> Any:
    from mcgyvr.rig import sharing as sharing_module

    settings: dict[str, Any] = {
        "enabled": True,
        "roles": ("head", "worker"),
        "image": "engine:rpc",
        "models_dir": str(models) if models else None,
        "endpoints": (LAN_ADDRESS,),
    }
    settings.update(changes)
    return sharing_module.Sharing(**settings)


def inventory(models: Path) -> Any:
    from mcgyvr.rig import inventory as inventory_module
    from mcgyvr.rig import protocol

    return inventory_module.Inventory(
        folder=models,
        models=(protocol.ModelInfo(name=MODEL, size_bytes=1024),),
        files={MODEL: f"dense/{MODEL}"},
    )


def interfaces() -> tuple[Any, ...]:
    import ipaddress

    return (
        ("eth0", ipaddress.IPv4Interface(f"{LAN_ADDRESS}/24")),
        ("lo", ipaddress.IPv4Interface("127.0.0.1/8")),
    )


def frame(kind: str, message_id: str = "c1", **body: Any) -> str:
    return json.dumps({"v": 1, "type": kind, "id": message_id, "body": body})


def tunnel_up_body(**changes: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "session_id": "s1",
        "address": f"{SELF}/24",
        "listen_port": 51820,
        "peers": [
            {
                "rig_id": "rig-peer",
                "public_key": PEER_KEY,
                "endpoints": [{"host": PEER_ADDRESS, "port": 51820, "kind": "lan"}],
                "allowed_ips": [f"{PEER}/32"],
            }
        ],
    }
    body.update(changes)
    return body


@dataclass
class Pool:
    docker: FakeDocker
    box: Box
    sessions: Any
    dispatcher: Any
    health: list[str]
    warmed: list[tuple[int, int]] = field(default_factory=list)
    warm_answers: list[bool] = field(default_factory=lambda: [True])
    warm_with: Any = None
    relay_port: int | None = 40001
    relayed: list[Any] = field(default_factory=list)
    logged: list[str] = field(default_factory=list)
    # the head's key each health check and warm-up was given, in order
    keys: list[tuple[str, str | None]] = field(default_factory=list)

    def report(self, message_id: str = "t1") -> dict[str, Any]:
        """The tunnel_report answering tunnel_up ``message_id``, once sent."""
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            found = [
                f
                for f in self.box.of_type("tunnel_report")
                if f.get("re") == message_id
            ]
            if found:
                return found[-1]
            time.sleep(0.005)
        raise AssertionError(f"no tunnel_report re {message_id} in {self.box.frames}")

    def up(self, message_id: str = "t1", **body: Any) -> dict[str, Any]:
        """Send tunnel_up; the tunnel_report that answers it."""
        answer = self.ask("tunnel_up", message_id, **body)
        assert answer is None, answer
        return self.report(message_id)

    def ask(
        self, kind: str, message_id: str = "c1", **body: Any
    ) -> dict[str, Any] | None:
        import json

        from tests import rig_schema

        reply = self.dispatcher.dispatch(frame(kind, message_id, **body), Stub())
        if reply is None:
            return None
        message: dict[str, Any] = json.loads(reply)
        rig_schema.validate(message, rig_schema.load(), "#/$defs/AgentMessage")
        return message

    def settle(self) -> None:
        assert self.sessions.settle(timeout=5.0)

    def renewals(self, session_id: str) -> int:
        """How many times ``session_id``'s tunnel lease has been renewed."""
        from mcgyvr.rig import pooled

        return self.docker.renewals(pooled.container_name(session_id, "tunnel"))

    def lease_renewed(self, session_id: str, since: int) -> None:
        """Wait until ``session_id``'s tunnel lease is renewed past ``since``
        renewals (:meth:`renewals`).

        This waits for the renewal itself, not for a fixed moment in which
        one is due: on a busy machine the session's thread may not run at all
        in that moment, and such a wait would measure how idle the machine
        is, not whether the session keeps its lease."""
        deadline = time.monotonic() + 5.0
        while self.renewals(session_id) <= since:
            assert time.monotonic() < deadline, (
                f"{session_id}'s lease was not renewed past {since}: "
                f"{self.sessions.state_of(session_id)}"
            )
            time.sleep(0.005)

    def wait_for(self, kind: str, state: str | None = None, count: int = 1) -> None:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            found = [
                f
                for f in self.box.of_type(kind)
                if state is None or f["body"].get("state") == state
            ]
            if len(found) >= count:
                return
            time.sleep(0.005)
        raise AssertionError(f"no {kind} {state or ''} in {self.box.frames}")


class Stub:
    def on_ack(self, ack: Any) -> None: ...

    def on_error(self, error: Any) -> None: ...


def hash_in_this_thread(
    paths: Sequence[Path], stop: threading.Event
) -> dict[Path, str]:
    """:func:`mcgyvr.rig.tensorcache.hash_files`, in the calling thread.

    The agent hashes in processes of their own at the lowest priority, which
    by design run only on CPU no other process wants: on a busy machine one
    took 4-13 s to name a 4 KiB file, most of it its interpreter's niced
    exit. A session test that waits a fixed time for the cache check would
    measure how idle the machine is. Here each file is named by the same
    :func:`~mcgyvr.rig.tensorcache.file_name`, at the test's own priority, so
    the check takes microseconds and the session's 5 s waits bound only the
    agent's own threads. ``hash_files`` itself is tested on its own, with no
    deadline."""
    from mcgyvr.rig import tensorcache

    found: dict[Path, str] = {}
    for path in paths:
        if stop.is_set():
            return {}
        try:
            found[path] = tensorcache.file_name(path)
        except OSError:
            continue  # a file that could not be read is left out
    return found


def quick_timing() -> Any:
    """A :class:`mcgyvr.rig.session.Timing` short enough for a test.

    Every wait on a container is a fraction of a second, and a tunnel port does
    not rest before it is taken again.
    """
    from mcgyvr.rig import session as rs

    return rs.Timing(
        tick_s=0.01,
        lease_s=60,
        renew_s=0.02,
        monitor_s=0.02,
        prepare_s=0.5,
        start_s=0.5,
        load_s=1.0,
        poll_s=0.01,
        grace_s=0.1,
        stop_wait_s=5.0,
        peer_lost_s=0.2,
        stall_s=5.0,
        warm_s=1.0,
        attempt_s=0.05,
        connect_s=2.0,
        port_rest_s=0.0,
    )


def make_pool(
    tmp_path: Path,
    *,
    rig_identity: Any = None,
    pins: Any = None,
    **sharing_changes: Any,
) -> Pool:
    from mcgyvr.rig import commands, pooled
    from mcgyvr.rig import session as rs

    docker = FakeDocker()
    box = Box()
    health: list[str] = ["loading", "ok"]

    made: list[Pool] = []

    def head_health(port: int, key: str | None) -> str:
        made[0].keys.append(("health", key))
        return health.pop(0) if len(health) > 1 else health[0]

    def bind_relay(grant: Any) -> int | None:
        pool = made[0]
        pool.relayed.append(grant)
        return pool.relay_port

    def warm_up(port: int, ctx: int, key: str | None) -> bool:
        pool = made[0]
        pool.warmed.append((port, ctx))
        pool.keys.append(("warm", key))
        if pool.warm_with is not None:
            return bool(pool.warm_with(port, ctx))
        return pool.warm_answers[0]

    machine = rs.Machine(
        sharing=lambda: sharing(tmp_path, **sharing_changes),
        report=report,
        inventory=lambda: inventory(tmp_path),
        interfaces=interfaces,
        owner=pooled.Owner(uid=1000, gid=1000, agent_pid=os.getpid()),
        cache_dir=tmp_path / "cache",
        # a port of its own each time, as the machine's free_port gives one
        free_port=itertools.count(18080).__next__,
        head_health=head_health,
        warm_up=warm_up,
        bind_relay=bind_relay,
    )
    logged: list[str] = []
    sessions = rs.Sessions(
        docker=docker,
        machine=machine,
        send=box.put,
        timing=quick_timing(),
        log=logged.append,
        rig_identity=rig_identity,
        pins=pins,
    )
    dispatcher = commands.Dispatcher()
    rs.register(dispatcher, sessions)
    made.append(Pool(docker, box, sessions, dispatcher, health, logged=logged))
    return made[0]


def prepared(pool: Pool, role: str = "worker") -> dict[str, Any]:
    assert pool.ask("session_prepare", "p1", session_id="s1", role=role) is None
    pool.wait_for("session_prepared")
    return pool.box.of_type("session_prepared")[0]
