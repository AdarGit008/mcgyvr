"""The `mcgyvr rig` verbs: the agent that holds a channel to a hub, and the
commands that join, run, inspect, leave, sync hitchhike rungs and crew units and set
what this machine lends.

`run_agent` is the substance: it wires sessions, relays, probes and hitchhike
units together behind one outbox and runs `agent.Agent` until a signal stops it
or the hub refuses it. `add_parser` registers the verbs; each `_<verb>` function
is what a parsed command line runs, and each returns the `Exit` code of its
outcome.
"""

from __future__ import annotations

import argparse
import ipaddress
import os
import signal
import sys
import time
import urllib.parse
from collections.abc import Callable, Mapping
from pathlib import Path
from types import FrameType
from typing import TYPE_CHECKING, Any

from mcgyvr import hostos
from mcgyvr.exits import Exit
from mcgyvr.hubwire import AGENT_PATH as AGENT_PATH
from mcgyvr.hubwire import SCOPE_VALUES, bearer, retired_audience

if TYPE_CHECKING:
    from mcgyvr.rig.credentials import Credentials
    from mcgyvr.rig.portmap import Consent
    from mcgyvr.rig.session import SessionHost
    from mcgyvr.rig.sharing import Sharing

#: How long opening the hub's websocket may take, in seconds.
CONNECT_TIMEOUT_S = 15.0
#: The uid and gid containers take as root: the unprivileged nobody account.
NOBODY = 65534

_SCHEMES = {"http": "ws", "https": "wss", "ws": "ws", "wss": "wss"}


class _RefusalError(Exception):
    "A well-formed address refused on policy; callers answer Exit.REFUSED."


def _is_this_machine(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def hub_address(
    address: str, *, carrying: str = "the rig token"
) -> urllib.parse.SplitResult:
    """Check a hub's address and hand it back split into parts.

    The scheme must be http, https, ws or wss; the address must name a host,
    carry no credentials, no query and no fragment, and give a port that is a
    number. A plain ws:// address for a hub off this machine is refused rather
    than rejected, since `carrying` (a token or a key) would cross the network in
    clear. Anything malformed raises ValueError.
    """
    parts = urllib.parse.urlsplit(address.strip())
    scheme = _SCHEMES.get(parts.scheme.lower())
    if scheme is None:
        raise ValueError("a hub's address starts https:// (or http:// on this machine)")
    if parts.username is not None or parts.password is not None:
        raise ValueError("a hub's address carries no credentials")
    if parts.query or parts.fragment:
        raise ValueError("a hub's address has no query and no fragment")
    host = (parts.hostname or "").lower()
    if not host:
        raise ValueError("the hub's address names no host")
    try:
        _ = parts.port
    except ValueError as exc:
        raise ValueError("the hub's address has a port that is not one") from exc
    if scheme == "ws" and not _is_this_machine(host):
        raise _RefusalError(
            f"{carrying} would cross the network in clear; use the hub's "
            "https:// address (http:// is taken only for a hub on this machine)"
        )
    return parts


def agent_url(hub: str) -> str:
    """The websocket URL to reach the hub `hub` names as its agent.

    The scheme becomes ws or wss, an IPv6 host is bracketed, the port is kept,
    and the agent path is appended unless the path already ends with it. The
    address goes through `hub_address`, then `websocket.parse_url` approves the
    URL that comes out.
    """
    parts = hub_address(hub)
    scheme = _SCHEMES[parts.scheme.lower()]
    host = (parts.hostname or "").lower()
    port = parts.port
    path = parts.path.rstrip("/")
    if not path.endswith(AGENT_PATH):
        path += AGENT_PATH
    shown_host = f"[{host}]" if ":" in host else host
    netloc = shown_host if port is None else f"{shown_host}:{port}"
    url = urllib.parse.urlunsplit((scheme, netloc, path, "", ""))
    from mcgyvr.rig import websocket

    websocket.parse_url(url)
    return url


def _agent_version() -> str:
    from mcgyvr import __version__
    from mcgyvr.rig import protocol

    if protocol.AGENT_VERSION.fullmatch(__version__):
        return __version__
    return "0.0.0+unknown"


def native_host(agent_pid: int) -> SessionHost | None:
    """The host a native rig's sessions run on, on a system whose units run
    natively by default (macOS, Windows), else ``None``: a Linux rig's
    sessions run in containers whatever its launcher says."""
    from mcgyvr.config import NATIVE_BY_DEFAULT

    if hostos.os_name() not in NATIVE_BY_DEFAULT:
        return None
    from mcgyvr.rig import userwg

    return userwg.NativeHost(agent_pid=agent_pid)


def run_agent(kept: Credentials, config: Path | None = None) -> int:
    """Run an agent for `kept` in the foreground and return its `Exit` code.

    What this machine lends comes from the sharing settings, so settings that
    will not load refuse the run. `config` is the setup folder whose units are
    shared, or None to let the loader default.

    Everything a hub can ask of this rig is built here and joined: sessions run
    in a pooled docker pool on a machine whose sharing, hardware report, model
    inventory, interfaces, ports and cache folder are read only when asked;
    hitchhike units share a setup's units; relays carry a session's traffic;
    probes measure the paths to peers. Each answers envelopes through one
    dispatcher and sends through one outbox. Containers left by a gone agent are
    swept first, a hitchhike-rungs refresher starts only when the hub key is in the
    environment, and SIGTERM and SIGHUP are routed to the agent's stop, with the
    earlier handlers put back after it ends. The code is Exit.OK when the agent
    was asked to stop and Exit.ERROR otherwise.
    """
    from mcgyvr import hubwire, seal
    from mcgyvr.fleet import roots
    from mcgyvr.rig import (
        agent,
        commands,
        credentials,
        hardware,
        hitchhike,
        identity,
        inventory,
        outbox,
        pooled,
        portmap,
        probe,
        protocol,
        relay,
        rungs,
        session,
        sharing,
        state,
        tunnel,
        websocket,
    )

    try:
        sharing.load()
    except sharing.SharingError as exc:
        print(f"error: {exc}; fix it or run `mcgyvr rig share --off`", file=sys.stderr)
        return int(Exit.REFUSED)
    # The identity key is made the first time a rig joins or runs, and kept.
    try:
        rig_identity = identity.ensure()
    except credentials.CredentialsError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return int(Exit.REFUSED)
    url = agent_url(kept.hub)
    version = _agent_version()
    headers = {
        **bearer(kept.token),
        "User-Agent": f"mcgyvr/{version}",
    }

    def connect() -> websocket.WebSocket:
        return websocket.connect(
            url,
            headers=headers,
            timeout=CONNECT_TIMEOUT_S,
            max_message=protocol.MAX_MESSAGE_BYTES,
        )

    def on_status(status: agent.Status) -> None:
        try:
            state.write(
                state.State(
                    hub=kept.hub,
                    pid=os.getpid(),
                    connected=status.connected,
                    rig_id=status.rig_id,
                    heartbeat_s=status.heartbeat_s,
                    last_ack_at=status.last_ack_at,
                    written_at=time.time(),
                    hosting_approved=status.hosting_approved,
                )
            )
        except OSError as exc:
            print(f"note: the agent's state was not written: {exc}", file=sys.stderr)

    # What the member chose on the hub for this rig to lend, from the hello's
    # ack: it wins over the lending file's cards, memory and cores while the
    # hub asks it (the file is left as the owner wrote it).
    choice = sharing.HubChoice()
    lending = choice.settings

    def on_lending(said: hubwire.Lending | None) -> None:
        if not choice.take(said):
            return
        if said is None:
            print("lending as this rig's settings say", file=sys.stderr)
            return
        try:
            held = {r.kind: r for r in lending().lent(last_report())}
        except hardware.HardwareError:
            held = {}
        ram, cpu = held.get(hubwire.RESOURCE_RAM), held.get(hubwire.RESOURCE_CPU)
        print(
            "lending as chosen on the hub: cards "
            f"{'all' if said.cards is None else list(said.cards)}, "
            f"{said.ram_mb} MiB RAM, {said.cpu_cores} cores; held to this "
            f"machine: {ram.total_mb if ram else 0} MiB RAM, "
            f"{cpu.cores if cpu else 0} cores",
            file=sys.stderr,
        )

    read: list[hardware.Report] = []

    def read_hardware() -> hardware.Report:
        report = hardware.read()
        read[:] = [report]
        return lending().lendable(report)

    def last_report() -> hardware.Report:
        return read[0] if read else hardware.read()

    held: dict[str | None, inventory.Inventory] = {}

    def models() -> inventory.Inventory:
        folder = lending().models_dir
        if folder not in held:
            held.clear()
            held[folder] = inventory.read(folder)
        return held[folder]

    # Windows has no uid: it is taken as root's, so the pooled owner is nobody
    # and no rpc cache is kept, as for an agent run by root.
    uid, gid = hostos.posix_ids() or (0, 0)
    owner = pooled.Owner(
        uid=uid or NOBODY, gid=gid if uid else NOBODY, agent_pid=os.getpid()
    )
    box = outbox.Outbox()
    native = native_host(os.getpid())
    sessions = session.Sessions(
        docker=pooled.Pool(),
        machine=session.Machine(
            sharing=lending,
            report=last_report,
            inventory=models,
            interfaces=tunnel.read_interfaces,
            owner=owner,
            cache_dir=roots.data_home() / "rpc-cache" if uid else None,
            free_port=session.free_port,
            head_health=session.head_health,
            warm_up=session.warm_up,
            bind_relay=session.bind_relay,
        ),
        send=box.put,
        native=native,
        rig_identity=rig_identity,
        pins=identity.Pins(),
    )
    # The parts of a rig: hitchhike units ride other rigs and offer this setup's
    # units to riders, relays carry what a session sends and receives, probes
    # measure the paths to peers. Each of them speaks through the one outbox.
    # One seal key per run of the agent, held in memory only: a rider seals its
    # ride to the unit with it, and the hub carries only what it cannot open. It
    # is made when a unit is first advertised, so a rig hosting nothing never
    # loads the cipher.
    key = seal.HostKey()
    told: list[str] = []

    def unit_key() -> seal.SealKey:
        """The run's key, said once: a rider's `rungs sync` prints the same id."""
        if not told:
            told.append(key.kid)
            print(f"riders seal to this run's key {key.kid[:8]}", file=sys.stderr)
        return key.unit_key

    units = hitchhike.Units(
        send=box.put,
        setup=lambda: hitchhike.load_setup(config),
        key=unit_key,
    )
    relays = relay.Relays(heads=sessions, send=box.put, units=units, key=key)
    sessions.on_end(relays.session_ended)
    probes = probe.Probes(
        send=box.put,
        port=lambda: None if sessions.running() else lending().listen_port,
        hosts=lambda: session.endpoint_hosts(lending(), tunnel.read_interfaces),
        own=lambda: tuple(i.ip for _, i in tunnel.read_interfaces()),
        lending=lambda: bool(lending().session_roles(last_report())),
    )
    sessions.before_prepare(lambda: probes.release(lending().listen_port))
    # The port forward, when the owner allowed it both here and on the hub:
    # mapped on the router when the hub asks, renewed, recorded until given
    # back, and given back when the agent stops (or the next one starts).
    mapper = portmap.Mapper(
        send=box.put,
        tunnel_ports=lambda: tuple(lending().tunnel_ports()),
        hosts=lambda: session.endpoint_hosts(lending(), tunnel.read_interfaces),
        consent=lambda: forward_consent(lending()),
        record=roots.data_home() / portmap.RECORD_FILE,
    )
    sessions.before_prepare(lambda: mapper.release_check(lending().listen_port))
    dispatcher = commands.Dispatcher()
    session.register(dispatcher, sessions)
    relay.register(dispatcher, relays)
    probe.register(dispatcher, probes)
    portmap.register(dispatcher, mapper)
    try:
        for name in sessions.sweep():
            print(f"removed {name}, left by an agent that is gone", file=sys.stderr)
    except pooled.PoolError as exc:
        if lending().enabled:
            print(
                f"note: this machine's containers were not read: {exc}", file=sys.stderr
            )

    # The hitchhike rungs kept beside the setup are refreshed from the hub only
    # while the personal hub key is in the environment.
    refresher = rungs.refresher_for(kept.hub, folder=config)
    if refresher is not None:
        print(
            f"hitchhike rungs: kept fresh from {kept.hub} with ${refresher.key_env}",
            file=sys.stderr,
        )

    if units.shares():
        print("hitchhike: sharing units of this setup with riders", file=sys.stderr)

    def offer() -> protocol.Offer | None:
        share = lending()
        hosts = session.endpoint_hosts(share, tunnel.read_interfaces)
        return session.offer(
            share,
            models(),
            hosts,
            sessions.running(),
            last_report(),
            cached=sessions.weight_cache(),
        )

    def online() -> None:
        sessions.online()
        units.online()

    def offline() -> None:
        relays.cancel_all()
        probes.close()
        sessions.offline()
        units.offline()

    def on_exit() -> None:
        relays.cancel_all()
        probes.close()
        sessions.close()
        units.close()
        mapper.close()

    def beat() -> None:
        if refresher is not None:
            refresher.tick()
        units.soon()

    running = agent.Agent(
        connect=connect,
        read_hardware=read_hardware,
        agent_version=version,
        on_status=on_status,
        dispatcher=dispatcher,
        outbox=box,
        offer=offer,
        on_online=online,
        on_offline=offline,
        on_exit=on_exit,
        hurry=sessions.waiting,
        on_hub_error=sessions.hub_error,
        on_beat=beat,
        on_lending=on_lending,
        identity_key=rig_identity.public_key,
    )
    sessions.on_end(lambda ended: running.beat_soon())

    def stop(signum: int, frame: FrameType | None) -> None:
        running.stop()

    print(
        f"agent for {kept.hub} as {credentials.shown(kept.token)}, identity key "
        f"{rig_identity.fingerprint}; Ctrl-C stops it",
        file=sys.stderr,
    )
    share = lending()
    try:
        report = last_report()
        roles = share.session_roles(report)
    except hardware.HardwareError:
        roles = ()
    if roles:
        print(
            f"lending: {', '.join(roles)} on "
            f"{session.offer(share, models(), (), (), report).runtime}",
            file=sys.stderr,
        )
    elif share.offered_roles():
        print("lending: no session role is offered on this machine", file=sys.stderr)
    if roles and native is None:
        print(port_forward_line(share), file=sys.stderr)
    for note in share.notes:
        print(f"note: {note}", file=sys.stderr)
    previous = {sig: signal.signal(sig, stop) for sig in hostos.stop_signals()}
    units.run_ticker()
    mapper.start()
    try:
        ended = running.run()
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    return int(Exit.OK if ended.stopped else Exit.ERROR)


def forward_consent(share: Sharing) -> Consent:
    """What the owner allowed on this rig for the port forward, from its
    lending settings (:class:`mcgyvr.rig.portmap.Consent`)."""
    from mcgyvr.rig import portmap

    return portmap.Consent(
        forward=share.port_forward, permanent=share.port_forward_permanent
    )


def port_forward_line(share: Sharing) -> str:
    """The line the agent starts with about the port forward: what this rig
    allows, as its own settings say, never what the hub says."""
    from mcgyvr.rig import portmap

    ports = list(share.tunnel_ports())
    if not share.port_forward:
        return (
            "port forward: not allowed on this rig, so the hub's ask is refused; "
            f"`{portmap.ALLOW_FORWARD}` allows it (agree to it on the hub's My "
            "rigs page too)"
        )
    lease = (
        "a permanent lease where the router grants no other"
        if share.port_forward_permanent
        else f"never a permanent lease (`{portmap.ALLOW_PERMANENT}` allows one)"
    )
    return (
        f"port forward: allowed on this rig; once agreed on the hub too, UDP "
        f"{ports[0]}-{ports[-1]} here are forwarded by UPnP or NAT-PMP on your "
        f"router, {lease}, given back when this agent stops; "
        "`mcgyvr rig share --no-port-forward` withdraws it"
    )


def _join(args: argparse.Namespace) -> int:
    from mcgyvr.rig import credentials

    token: str = args.token
    if token == "-":
        token = sys.stdin.readline().strip()
    hub: str = args.hub.strip().rstrip("/")
    try:
        agent_url(hub)
    except _RefusalError as refused:
        print(f"error: {refused}", file=sys.stderr)
        return int(Exit.REFUSED)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return int(Exit.USAGE)
    wanted = credentials.Credentials(hub=hub, token=token)
    try:
        kept = credentials.load()
    except credentials.CredentialsError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return int(Exit.REFUSED)
    if kept is not None and kept != wanted:
        print(
            f"error: this machine is joined to {kept.hub} as "
            f"{credentials.shown(kept.token)}; run `mcgyvr rig leave` first",
            file=sys.stderr,
        )
        return int(Exit.REFUSED)
    try:
        where = credentials.save(wanted)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return int(Exit.USAGE)
    except credentials.CredentialsError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return int(Exit.REFUSED)
    print(
        f"joined {hub} as {credentials.shown(token)}; the token is kept in {where}",
        flush=True,
    )
    if args.port_forward is not None:
        not_kept = _keep_port_forward(args.port_forward)
        if not_kept is not None:
            return not_kept
    return run_agent(wanted, _named(args))


def _keep_port_forward(allowed: bool) -> int | None:
    """Keep the owner's word on the port forward in the lending settings, as
    `rig join --port-forward` gives it; the exit code when it is not kept."""
    from dataclasses import replace

    from mcgyvr.rig import sharing

    try:
        kept = sharing.load()
        where = sharing.save(replace(kept, port_forward=allowed))
    except sharing.SharingError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return int(Exit.REFUSED)
    print(
        f"port forward: {'allowed' if allowed else 'not allowed'} on this rig, "
        f"kept in {where}",
        flush=True,
    )
    return None


def _named(args: argparse.Namespace) -> Path | None:
    """The setup folder --config named, or None to let the caller default."""
    named: str | None = getattr(args, "config", None)
    return Path(named) if named else None


def _kept() -> Credentials | int:
    from mcgyvr.rig import credentials

    try:
        kept = credentials.load()
    except credentials.CredentialsError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return int(Exit.REFUSED)
    if kept is None:
        print(
            "error: this machine has joined no hub; "
            "`mcgyvr rig join <hub-url> --token <token>`",
            file=sys.stderr,
        )
        return int(Exit.ERROR)
    return kept


def _run(args: argparse.Namespace) -> int:
    kept = _kept()
    return kept if isinstance(kept, int) else run_agent(kept, _named(args))


def _ago(at: float) -> str:
    seconds = max(0, round(time.time() - at))
    return f"{seconds} s ago"


def _status(args: argparse.Namespace) -> int:
    from mcgyvr.rig import agent, credentials, hardware, session, state

    try:
        kept = credentials.load()
    except credentials.CredentialsError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return int(Exit.REFUSED)
    if kept is None:
        print("not joined to a hub")
        return int(Exit.ERROR)
    print(f"hub:     {kept.hub}")
    print(f"token:   {credentials.shown(kept.token)} (kept in {credentials.path()})")
    _say_identity()
    last = state.read()
    if last is None or last.hub != kept.hub:
        print("agent:   no word from an agent yet")
    else:
        running = "running" if session._alive(last.pid) else "not running"
        # A state file outlives the agent that wrote it, so the pid it names
        # is checked for life; the hub's rig id is masked before printing.
        rig = (
            f"the hub's rig {agent.shown(last.rig_id)}"
            if last.rig_id
            else "no hub rig id yet"
        )
        heard = f"; last ack {_ago(last.last_ack_at)}" if last.last_ack_at else ""
        link = "online" if last.connected else "offline"
        print(f"agent:   {running} (pid {last.pid}), {link} as {rig}{heard}")
        _say_hosting(last.hosting_approved)
    try:
        report = hardware.read()
    except hardware.HardwareError as exc:
        print(f"machine: not read: {exc}")
        _say_credits(kept.hub)
        return int(Exit.OK)
    print(
        f"machine: {report.machine_id}; {len(report.cards)} cards; "
        f"{report.ram_total_mb} MiB RAM"
    )
    for card in report.cards:
        print(
            f"  card {card.index}: {card.name}, {card.vram_total_mb} MiB "
            f"({card.vram_free_mb} MiB free)"
        )
    for note in report.notes:
        print(f"  note: {note}")
    _say_lent(report)
    _say_credits(kept.hub)
    return int(Exit.OK)


def _say_identity() -> None:
    """Print this rig's identity key fingerprint, for its owner to compare with
    what the hub and the peers show, or why it is not read."""
    from mcgyvr.rig import credentials, identity

    try:
        mine = identity.load()
    except credentials.CredentialsError as exc:
        print(f"identity: not read: {exc}")
        return
    if mine is None:
        print("identity: none yet; the agent makes one when it next runs")
        return
    print(f"identity: {mine.fingerprint} (kept in {identity.path()})")


def _say_hosting(approved: bool | None) -> None:
    """Print whether a hub admin has approved this member to host strangers, as
    the last ack said. Nothing is printed when the hub has not said (an older
    hub, or no ack yet): ``approved`` is then None."""
    if approved is None:
        return
    print(
        "hosting: approved to host"
        if approved
        else "hosting: waiting for admin approval"
    )


def _peers(args: argparse.Namespace) -> int:
    """List the peers whose identity keys this rig pinned, or forget one."""
    from mcgyvr import hubwire
    from mcgyvr.rig import credentials, identity

    pins = identity.Pins()
    try:
        if args.forget is not None:
            if pins.forget(args.forget):
                print(
                    f"forgot peer {args.forget}: the identity key it next shows is "
                    "pinned anew, so compare its fingerprint with its owner"
                )
                return int(Exit.OK)
            print(f"peer {args.forget} is not pinned; nothing to forget")
            return int(Exit.OK)
        pinned = pins.all()
    except credentials.CredentialsError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return int(Exit.REFUSED)
    if not pinned:
        print("no peer pinned yet")
        return int(Exit.OK)
    for rig_id, key in sorted(pinned.items()):
        print(f"{rig_id}  {hubwire.identity_fingerprint(key)}")
    return int(Exit.OK)


def _say_lent(report: Any) -> None:
    """Print what this rig advertises as lent on the machine `report` reads, or
    why it lends nothing."""
    from mcgyvr.hubwire import CARD_KINDS, RESOURCE_CPU
    from mcgyvr.rig import sharing

    try:
        share = sharing.load()
    except sharing.SharingError as exc:
        print(f"lends:   nothing ({exc})")
        return
    lent = share.lendable(report).lent
    if not lent:
        if not share.enabled:
            why = "lending is off"
        elif not share.session_roles(report):
            why = "no session role is offered on this machine"
        else:
            why = "nothing reaches the hub's lending floor"
        print(f"lends:   nothing ({why})")
        return
    lines = []
    for resource in lent:
        if resource.kind in CARD_KINDS:
            lines.append(
                f"card {resource.index}: {resource.name}, {resource.total_mb} MiB "
                f"{resource.figure} ({resource.kind}, {resource.backend})"
            )
        elif resource.kind == RESOURCE_CPU:
            lines.append(f"cpu {resource.cores} cores")
        else:
            lines.append(f"{resource.kind} {resource.total_mb} MiB {resource.figure}")
    print(f"lends:   {lines[0]}")
    for line in lines[1:]:
        print(f"         {line}")
    if not any(resource.kind in CARD_KINDS for resource in lent):
        print(
            "         memory and cores run a whole model on the CPU, no card: "
            "the hub places a cpu head here when no card in the pool holds the "
            "model (it earns no standby yet)"
        )


def _say_credits(hub: str) -> None:
    """Print the member's balance as the hub answers it, asked with the
    personal hub key in the variable the setup's syncs name (:func:`rungs.key_env`,
    ``$MCGYVR_HUB_API_KEY`` where they name none); a note when it is not read."""
    from mcgyvr.config import ConfigError, config_path
    from mcgyvr.rig import agent, rungs

    try:
        key_env = rungs.key_env(config_path())
    except (ConfigError, rungs.SyncError):
        key_env = rungs.KEY_ENV  # no setup to read it from: the default
    key = os.environ.get(key_env)
    if not key:
        print(f"credits: set ${key_env} to your personal hub key to see them")
        return
    try:
        balance = rungs.balance(hub, key)
    except (rungs.HubAnswerError, rungs.SyncError, _RefusalError, ValueError) as exc:
        print(f"credits: not read: {agent.shown(str(exc))}")
        return
    print(f"credits: {balance}")


def _leave(args: argparse.Namespace) -> int:
    from mcgyvr.rig import credentials, state

    had = credentials.remove()
    state.remove()
    if not had:
        print("not joined to a hub; nothing to leave")
        return int(Exit.OK)
    print(
        "left: the rig token is forgotten here. The rig stays on the hub until "
        "you delete it there or rotate its token, and an agent still running "
        "keeps its channel until it is stopped."
    )
    return int(Exit.OK)


def _hub_sync(args: argparse.Namespace) -> tuple[str, str, str, Path] | int:
    """The hub, the key, its variable's name and the setup folder a sync of
    ``rungs`` or ``crew`` names, or the exit code it refuses with."""
    from mcgyvr.config import ConfigError, config_path
    from mcgyvr.fleet.files import is_variable_name
    from mcgyvr.rig import credentials, rungs

    key_env: str = args.key_env
    if not is_variable_name(key_env):
        print(
            f"error: {key_env!r} is not a variable's name; --key-env takes the "
            "NAME of the variable holding your personal hub key, never the key",
            file=sys.stderr,
        )
        return int(Exit.USAGE)
    hub: str | None = args.hub
    if hub is None:
        try:
            kept = credentials.load()
        except credentials.CredentialsError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return int(Exit.REFUSED)
        if kept is None:
            print(
                "error: this machine has joined no hub; name the hub with --hub",
                file=sys.stderr,
            )
            return int(Exit.ERROR)
        hub = kept.hub
    try:
        hub_address(hub, carrying=rungs.CARRYING)
    except _RefusalError as refused:
        print(f"error: {refused}", file=sys.stderr)
        return int(Exit.REFUSED)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return int(Exit.USAGE)
    key = os.environ.get(key_env)
    if not key:
        print(
            f"error: ${key_env} is not set; export your personal hub key in it "
            "(or name another variable with --key-env), never on the command line",
            file=sys.stderr,
        )
        return int(Exit.ERROR)
    try:
        folder = _named(args) or config_path()
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return int(Exit.ERROR)
    return hub, key, key_env, folder


def _rungs_sync(args: argparse.Namespace) -> int:
    from mcgyvr import policy_line
    from mcgyvr.config import RIDE_SCOPE, ConfigError, load
    from mcgyvr.hubwire import SCOPE_ANYONE
    from mcgyvr.rig import rungs

    named = _hub_sync(args)
    if isinstance(named, int):
        return named
    hub, key, key_env, folder = named
    wanted: str | None = args.ride_scope
    change = None
    if wanted is not None:
        # checked before the hub is asked, written once its answer is kept
        try:
            change = policy_line.rewrite(folder, "ride_scope", wanted)
            try:
                policy_line.loads_with(change)
            except ConfigError:
                # as the sync reads it: hitchhike.yaml is what it rewrites
                policy_line.loads_with(change, hitchhike_kept=False)
        except (OSError, UnicodeDecodeError) as exc:
            print(f"error: cannot read {folder}: {exc}", file=sys.stderr)
            return int(Exit.ERROR)
        except ConfigError as exc:
            print(
                f"error: {folder} would not load with ride_scope: {wanted}, so "
                f"nothing was written: {exc}",
                file=sys.stderr,
            )
            return int(Exit.ERROR)
    try:
        rides, where = rungs.sync(folder, hub, key, key_env, ride_scope=wanted)
    except rungs.PrivateSetupError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return int(Exit.REFUSED)
    except rungs.HubAnswerError as exc:
        print(f"error: {exc}; the hitchhike rungs kept are unchanged", file=sys.stderr)
        return int(Exit.REFUSED)
    except (rungs.SyncError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return int(Exit.ERROR)
    if change is not None and change.before != wanted:
        try:
            policy_line.write(change)
        except OSError as exc:
            # hitchhike.yaml names the new scope; the policy's, narrower or
            # wider, is what a ride is held to until it is written
            print(f"error: cannot write {change.target}: {exc}", file=sys.stderr)
            return int(Exit.ERROR)
        before = change.before or f"{RIDE_SCOPE} (unset)"
        print(f"ride scope: {before} -> {wanted} in {change.target}")
        if wanted == SCOPE_ANYONE:
            print(
                "opted in: this setup's hitchhike rungs may now ride on any host the "
                "hub matches you to. From the hub:"
            )
    print(rides.privacy)
    if not rides.ride:
        print(
            "riding is off on the hub, so no hitchhike rung is kept; turn it on there"
        )
    print(f"kept {len(rides.rungs)} hitchhike rung(s) in {where}")
    for each in rides.rungs:
        print(
            f"  {each.name}  {each.position}  x{each.width}  {each.served_model}, "
            f"hosted by {each.hosted_by}, {each.sealing}"
        )
    for name in rides.unsealed:
        print(rungs.unsealed_note(name))
    try:
        config = load(folder)
        fanout, scope = config.ladder.fanout, config.ride_scope
    except ConfigError:
        fanout, scope = "idle", wanted or RIDE_SCOPE
    said = rungs.ride_scope_line(rides, scope)
    if said is not None:
        print(said)
    if rides.rungs and fanout != "idle":
        print(
            f"note: hitchhike rungs take work only under `fanout: idle`; this "
            f"ladder's is `{fanout}`"
        )
    return int(Exit.OK)


def _crew_sync(args: argparse.Namespace) -> int:
    from mcgyvr.rig import crew, rungs

    named = _hub_sync(args)
    if isinstance(named, int):
        return named
    hub, key, key_env, folder = named
    try:
        lent, where = crew.sync(folder, hub, key, key_env)
    except rungs.HubAnswerError as exc:
        print(f"error: {exc}; the crew units kept are unchanged", file=sys.stderr)
        return int(Exit.REFUSED)
    except (rungs.SyncError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return int(Exit.ERROR)
    print(f"kept {len(lent)} crew unit(s) in {where}")
    for each in lent:
        print(f"  {each.name}  x{each.width}  {each.model}")
    return int(Exit.OK)


def _maybe_number(text: str) -> int | None:
    return None if text == "none" else int(text)


def _beyond_the_machine(wanted: Any, changes: Mapping[str, object]) -> list[str]:
    """What of a lend the machine, read now, cannot give: memory and cores lent
    and cards listed are held to it when one of them changes. A machine that
    cannot be read refuses a lend of memory or cores (nothing to hold them to)."""
    from mcgyvr.rig import hardware

    asked = {"ram_mb", "cpu_cores", "cards"} & set(changes)
    lends_any = wanted.ram_mb or wanted.cpu_cores or wanted.cards
    if not asked or not lends_any:
        return []
    try:
        report = hardware.read()
    except hardware.HardwareError as exc:
        if wanted.ram_mb or wanted.cpu_cores:
            return [
                f"what to lend is held to this machine, which could not be read: {exc}"
            ]
        return []
    return list(wanted.refusals(report))


def _share(args: argparse.Namespace) -> int:
    from dataclasses import replace

    from mcgyvr.hubwire import LEND_FLOOR_CORES, LEND_FLOOR_MB, RESOURCE_RAM
    from mcgyvr.rig import credentials, sharing, state

    try:
        kept = sharing.load()
    except sharing.SharingError as exc:
        print(f"error: {exc}", file=sys.stderr)
        if args.on is None or args.on:
            return int(Exit.REFUSED)
        kept = sharing.Sharing()
    changes: dict[str, object] = {}
    try:
        if args.on is not None:
            changes["enabled"] = args.on
        if args.image is not None:
            changes["image"] = None if args.image == "none" else args.image
        if args.ring_image is not None:
            changes["ring_image"] = (
                None if args.ring_image == "none" else args.ring_image
            )
        if args.roles is not None:
            changes["roles"] = tuple(r for r in args.roles.split(",") if r)
        if args.cards is not None:
            changes["cards"] = (
                None
                if args.cards == "all"
                else tuple(int(c) for c in args.cards.split(",") if c)
            )
        if args.max_ram_mb is not None:
            changes["max_ram_mb"] = _maybe_number(args.max_ram_mb)
        if args.models is not None:
            changes["models_dir"] = (
                None if args.models == "none" else os.path.abspath(args.models)
            )
        if args.endpoints is not None:
            changes["endpoints"] = (
                () if args.endpoints == "none" else tuple(args.endpoints.split(","))
            )
        if args.listen_port is not None:
            changes["listen_port"] = args.listen_port
        if args.cache is not None:
            changes["cache"] = args.cache
        if args.cache_max_mb is not None:
            changes["cache_max_mb"] = args.cache_max_mb
        if args.ram_mb is not None:
            changes["ram_mb"] = int(args.ram_mb)
        if args.cpu_cores is not None:
            changes["cpu_cores"] = int(args.cpu_cores)
        if args.launcher is not None:
            changes["launcher"] = args.launcher
        if args.port_forward is not None:
            changes["port_forward"] = args.port_forward
        if args.permanent_forward is not None:
            changes["port_forward_permanent"] = args.permanent_forward
        if args.ring_links is not None:
            changes["ring_links"] = args.ring_links
        if args.hub_head is not None:
            changes["hub_head"] = args.hub_head
    except ValueError:
        print("error: a number was asked for and something else given", file=sys.stderr)
        return int(Exit.USAGE)
    wanted = replace(kept, **changes)  # type: ignore[arg-type]
    if wanted.enabled and wanted.image is None and not wanted.native_here():
        print(
            "error: lending runs in an engine image; name it with --image",
            file=sys.stderr,
        )
        return int(Exit.USAGE)
    if changes:
        try:
            sharing.read(sharing.as_data(wanted))
            wanted.lending.validate()  # the wire's lending rules, floors included
        except sharing.SharingError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return int(Exit.USAGE)
        except ValueError as exc:
            print(
                f"error: {exc} (0 lends none; the least the hub counts as lent is "
                f"{LEND_FLOOR_MB[RESOURCE_RAM]} MiB of RAM, {LEND_FLOOR_CORES} cores)",
                file=sys.stderr,
            )
            return int(Exit.USAGE)
        refused = _beyond_the_machine(wanted, changes)
        if refused:
            for line in refused:
                print(f"error: {line}", file=sys.stderr)
            return int(Exit.REFUSED)
        try:
            where = sharing.save(wanted)
        except sharing.SharingError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return int(Exit.USAGE)
        print(f"kept in {where}")
    roles = wanted.offered_roles()
    print(f"lending: {'on' if wanted.enabled else 'off'}")
    print(f"roles:   {', '.join(roles) if roles else 'none offered'}")
    # Serving strangers (the general pool's `anyone`, riders on your units) waits
    # on a hub admin approving this member once; the agent learns it from the ack
    # (as of its last connect). Show it only for the hub this machine is joined to
    # now, so a state file left by a hub since left is not read as the current one.
    last = state.read()
    try:
        joined = credentials.load()
    except credentials.CredentialsError:
        joined = None
    if last is not None and joined is not None and last.hub == joined.hub:
        _say_hosting(last.hosting_approved)
    if wanted.native_here():
        print("image:   none (launcher native: the pinned llama.cpp build)")
    else:
        print(f"image:   {wanted.image or 'none'}")
        if wanted.ring_image is not None:
            from mcgyvr.rig.session import ring_image_fault

            fault = ring_image_fault(wanted)
            print(f"ring:    {wanted.ring_image} ({fault or 'the pinned ring build'})")
        if wanted.ring_links:
            print("ring:    links on (takes a session's worker <-> worker peers)")
        if wanted.hub_head:
            from mcgyvr.rig.session import rig_builds, takes_hub_head

            if takes_hub_head(wanted, rig_builds(wanted)):
                print(f"hub head: allowed: {sharing.HUB_HEAD_CONSENT}")
            else:
                print(
                    f"hub head: consent given ({sharing.HUB_HEAD_CONSENT}); no "
                    "build this rig offers can run the role yet, so it is not "
                    "offered"
                )
    cards = "all" if wanted.cards is None else ", ".join(map(str, wanted.cards))
    print(f"cards:   {cards} (each lent whole)")
    print(f"ram:     {wanted.container_mb()} MiB per container")
    print(f"models:  {wanted.models_dir or 'none (no head)'}")
    endpoints = (
        ", ".join(wanted.endpoints)
        if wanted.endpoints
        else "none named: set --endpoints"
        if wanted.native_here()
        else "this machine's LAN"
    )
    ports = wanted.tunnel_ports()
    udp = f"{ports[0]}" if len(ports) == 1 else f"{ports[0]}-{ports[-1]}"
    print(f"tunnel:  udp {udp} on {endpoints} (one port per session at once)")
    cache = f"up to {wanted.cache_max_mb} MiB" if wanted.cache else "off"
    print(f"cache:   {cache}")
    print(f"lent ram: {f'{wanted.ram_mb} MiB' if wanted.ram_mb else 'none'}")
    print(f"lent cpu: {f'{wanted.cpu_cores} cores' if wanted.cpu_cores else 'none'}")
    forward = "allowed" if wanted.port_forward else "not allowed"
    if wanted.port_forward:
        permanent = "a permanent one too" if wanted.port_forward_permanent else "none"
        forward += f", with a lease (permanent leases: {permanent})"
    print(f"forward: {forward} on this rig (the hub asks only once agreed there too)")
    if changes.get("port_forward"):
        print(
            "note:    a running agent offers the forward from its next hello; "
            "stop it and `mcgyvr rig run` to offer it now"
        )
    for note in wanted.notes:
        print(f"note:    {note}")
    return int(Exit.OK)


def _audience(value: str) -> str:
    """An audience as typed, refused with the word to write when it is an old
    one (`hubwire.retired_audience`); argparse's `choices` checks the rest."""
    retired = retired_audience(value)
    if retired is not None:
        raise argparse.ArgumentTypeError(retired)
    return value


def _sync_parser(
    verbs: argparse._SubParsersAction[argparse.ArgumentParser],
    add_config: Callable[..., None],
    *,
    help: str,
    written: str,
    func: Callable[[argparse.Namespace], int],
) -> argparse.ArgumentParser:
    """Add a `sync` verb under `verbs`: the hub to ask, the key's variable and
    the setup whose `written` file it rewrites. Returns its parser."""
    sync = verbs.add_parser("sync", help=help)
    sync.add_argument(
        "--hub",
        metavar="HUB_URL",
        help="the hub to ask (default: the one this machine joined)",
    )
    sync.add_argument(
        "--key-env",
        default="MCGYVR_HUB_API_KEY",
        metavar="NAME",
        help="the NAME of the variable holding your personal hub key "
        "(default: MCGYVR_HUB_API_KEY)",
    )
    add_config(sync, what=f"setup whose {written} is written")
    sync.set_defaults(func=func)
    return sync


def _forward_switch(parser: argparse.ArgumentParser) -> None:
    """Add --port-forward and --no-port-forward: the owner's word, on this rig,
    on the hub's UDP port forward (off until given)."""
    switch = parser.add_mutually_exclusive_group()
    switch.add_argument(
        "--port-forward",
        dest="port_forward",
        action="store_const",
        const=True,
        help="allow the hub's UDP port forward of this rig's tunnel ports on "
        "your router (UPnP or NAT-PMP), once agreed on the hub too",
    )
    switch.add_argument(
        "--no-port-forward",
        dest="port_forward",
        action="store_const",
        const=False,
        help="refuse it (the default)",
    )


def add_parser(
    sub: argparse._SubParsersAction[argparse.ArgumentParser],
    *,
    add_config: Callable[..., None],
) -> None:
    """Add the `rig` verb and the verbs under it: join, run, status, leave, peers,
    rungs sync, crew sync and share, each with the defaults its parser starts
    from.

    `add_config` attaches the setup option to the verbs that read a setup.
    """
    rig = sub.add_parser("rig", help="publish this machine as a rig of a hub")
    verbs = rig.add_subparsers(dest="rig_command", required=True)
    join = verbs.add_parser(
        "join",
        help="keep a hub's rig token and run the agent in the foreground",
    )
    join.add_argument(
        "hub",
        metavar="HUB_URL",
        help="the hub's address, https:// (http:// only for a hub on this machine)",
    )
    join.add_argument(
        "--token",
        required=True,
        metavar="TOKEN",
        help="the rig token the hub showed when the rig was created; - reads it "
        "from stdin",
    )
    _forward_switch(join)
    add_config(join, what="setup whose units the agent shares")
    join.set_defaults(func=_join, port_forward=None)
    run = verbs.add_parser("run", help="run the agent again from the kept token")
    add_config(run, what="setup whose units the agent shares")
    run.set_defaults(func=_run)
    status = verbs.add_parser(
        "status", help="what is kept, what the agent last heard, what this reads as"
    )
    status.set_defaults(func=_status)
    leave = verbs.add_parser("leave", help="forget the rig token here")
    leave.set_defaults(func=_leave)
    peers = verbs.add_parser(
        "peers",
        help="the peers whose identity keys this rig pinned, with their fingerprints",
    )
    peers.add_argument(
        "--forget",
        metavar="RIG_ID",
        help="forget one peer's pinned key, after its owner rotated it and you "
        "compared the new fingerprint with them",
    )
    peers.set_defaults(func=_peers)
    rungs = verbs.add_parser("rungs", help="the hitchhike rungs the hub matched you to")
    rung_verbs = rungs.add_subparsers(dest="rungs_command", required=True)
    rungs_sync = _sync_parser(
        rung_verbs,
        add_config,
        help="keep the hub's hitchhike rungs in the setup's hitchhike.yaml, replacing "
        "the ones kept",
        written="hitchhike.yaml",
        func=_rungs_sync,
    )
    rungs_sync.add_argument(
        "--ride-scope",
        type=_audience,
        choices=SCOPE_VALUES,
        metavar="SCOPE",
        help="set the setup's ride_scope first: whose rigs may read its rides, "
        "own, crew (the default) or anyone, an opt-in that shows the hub's "
        "privacy text",
    )
    crew = verbs.add_parser(
        "crew", help="the units your crews lend you through the hub"
    )
    crew_verbs = crew.add_subparsers(dest="crew_command", required=True)
    _sync_parser(
        crew_verbs,
        add_config,
        help="keep the units your crews lend you in the setup's crew.yaml, "
        "replacing the ones kept",
        written="crew.yaml",
        func=_crew_sync,
    )
    share = verbs.add_parser(
        "share",
        aliases=["lend"],
        help="what this rig lends to the hub's sessions; change it",
    )
    switch = share.add_mutually_exclusive_group()
    switch.add_argument("--on", dest="on", action="store_const", const=True)
    switch.add_argument("--off", dest="on", action="store_const", const=False)
    share.add_argument("--image", help="the engine image sessions run in (none)")
    share.add_argument(
        "--ring-image",
        help="the image of the pinned ring build, by its digest, or none",
    )
    share.add_argument("--roles", help="worker, head, or worker,head")
    share.add_argument(
        "--cards", help="card indexes lent, each whole, comma separated, or all"
    )
    share.add_argument(
        "--max-ram-mb", help="the memory each container may take, or none"
    )
    share.add_argument("--models", help="the folder models are served from, or none")
    share.add_argument("--endpoints", help="LAN addresses to be reached at, or none")
    share.add_argument(
        "--listen-port",
        type=int,
        help="the first tunnel UDP port; each further session at once takes the next",
    )
    cache = share.add_mutually_exclusive_group()
    cache.add_argument("--cache", dest="cache", action="store_const", const=True)
    cache.add_argument("--no-cache", dest="cache", action="store_const", const=False)
    share.add_argument("--cache-max-mb", type=int, help="the worker cache's size")
    share.add_argument(
        "--ram-mb",
        help="host memory lent to whole models this rig heads, in MiB, or 0",
    )
    share.add_argument(
        "--cpu-cores", help="cores lent to whole models this rig heads, or 0"
    )
    from mcgyvr.config import LAUNCHERS

    share.add_argument(
        "--launcher",
        choices=LAUNCHERS,
        help="docker: sessions run in containers; native (macOS, Windows): "
        "through the mcgyvr-wg helper on the pinned llama.cpp build, head only",
    )
    _forward_switch(share)
    permanent = share.add_mutually_exclusive_group()
    permanent.add_argument(
        "--permanent-forward",
        dest="permanent_forward",
        action="store_const",
        const=True,
        help="let the port forward take a permanent lease on a router that "
        "grants no other (given back when the agent stops)",
    )
    permanent.add_argument(
        "--no-permanent-forward",
        dest="permanent_forward",
        action="store_const",
        const=False,
    )
    ring = share.add_mutually_exclusive_group()
    ring.add_argument(
        "--ring-links",
        dest="ring_links",
        action="store_const",
        const=True,
        help="take a session's worker <-> worker ring peers (off until given)",
    )
    ring.add_argument(
        "--no-ring-links", dest="ring_links", action="store_const", const=False
    )
    hub_head = share.add_mutually_exclusive_group()
    hub_head.add_argument(
        "--hub-head",
        dest="hub_head",
        action="store_const",
        const=True,
        help="head sessions for rigs that dial in: the session tunnel ports "
        "accept UDP from any source, and this rig lends its CPU cores and RAM, "
        "no card (off until given)",
    )
    hub_head.add_argument(
        "--no-hub-head", dest="hub_head", action="store_const", const=False
    )
    share.set_defaults(
        func=_share,
        on=None,
        cache=None,
        port_forward=None,
        permanent_forward=None,
        ring_links=None,
        hub_head=None,
    )
