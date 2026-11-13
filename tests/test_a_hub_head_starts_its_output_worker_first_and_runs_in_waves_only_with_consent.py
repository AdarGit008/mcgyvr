"""A hub head starts its output worker first, and runs in waves, only with consent.

A rig whose owner gave the ``hub_head`` consent (off until given) names the
``hub_head`` feature in its hello, and only while it offers, in containers, the
head role on a build whose pin says its llama-server takes ``--output-dev`` and
runs its slots in waves (``Pin.hub_head``). The frames of a session prepared
while it named it are read with the hub-head fields; with the consent off the
rig names, reads and starts what it always did.

A ``head_start`` with ``output_local`` is a hub head: every layer on the
session's rpc devices, and the output layer on an output worker, an rpc server
on the CPU of this rig, on the loopback of the session's tunnel namespace,
started and listening before the head and ended with the session. It is the
last rpc device (``RPC<n>``), with a share of 0 and ``--output-dev`` on it;
the head runs star only, at the start's micro-batch and slots, with
``LLAMA_WAVE_DISPATCH`` when the start names its waves. The head keeps one of
the cores lent and the output worker computes on the rest; the memory lent is
split between the two. A head asked for waves that its log does not say it
turned on, or whose waves do not overlap, fails its start. Waves, a micro-batch
or more than 16 slots come with ``output_local`` alone. A hub head's tunnel
port is published on addresses this machine has, in place of a public one a
1:1 NAT maps onto it.
"""

from __future__ import annotations

import dataclasses
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from mcgyvr import hubwire
from mcgyvr.rig import pooled, protocol, session, sessionwire, sharing
from mcgyvr.serving import llamacpp
from mcgyvr.serving.release import Asset, Release
from tests import rig_pool_fakes as fakes

RING_DIGEST = "sha256:" + "a" * 64
RING_IMAGE = f"registry.example/llama-ring@{RING_DIGEST}"
MIRROR = f"mirror.example/ring@{RING_DIGEST}"
RING_HEAD = "/opt/ring/llama-server"
RING_WORKER = "/opt/ring/ggml-rpc-server"
KEYS = ("B" * 42 + "g=", "C" * 42 + "w=", "D" * 42 + "Q=")
WORKERS = ("198.51.100.1", "198.51.100.3", "198.51.100.4")
#: A hub head's lend: no card, 8 GiB and 4 cores, the ring build named.
HUB_HEAD_LEND: dict[str, Any] = {
    "roles": ("head",),
    "cards": (),
    "ram_mb": 8192,
    "cpu_cores": 4,
    "ring_image": MIRROR,
    "hub_head": True,
}
WAVES_LINE = (
    "0.07.054.099 I srv    load_model: wave dispatch enabled with {} "
    "disjoint-slot waves\n"
)
SessionCode = sessionwire.SessionCode


def _pin(**changes: Any) -> llamacpp.Pin:
    fields: dict[str, Any] = {
        "id": llamacpp.RING_ID,
        "repo": "example/llama-ring",
        "tag": "r1",
        "rpc_proto": (7, 3),
        "ring": True,
        "release": Release(
            repo="example/llama-ring", tag="r1", assets=(Asset("r1.zip", 10, "0" * 64),)
        ),
        "image": RING_IMAGE,
        "head_binary": RING_HEAD,
        "worker_binary": RING_WORKER,
        "hub_head": True,
    }
    fields.update(changes)
    return llamacpp.Pin(**fields)


def _share(tmp_path: Path, **changes: Any) -> sharing.Sharing:
    made: sharing.Sharing = fakes.sharing(tmp_path, **{**HUB_HEAD_LEND, **changes})
    return made


# --- the consent and what the hello names --------------------------------------


def test_the_consent_is_off_and_unwritten_until_given() -> None:
    assert sharing.Sharing().hub_head is False
    assert "hub_head" not in sharing.as_data(sharing.Sharing())
    kept = sharing.read({"hub_head": True})
    assert kept.hub_head is True
    assert sharing.as_data(kept)["hub_head"] is True
    assert sharing.read({"hub_head": False}).hub_head is False
    with pytest.raises(sharing.SharingError, match="hub_head: not true or false"):
        sharing.read({"hub_head": "yes"})


def test_the_consent_says_what_it_allows() -> None:
    said = sharing.HUB_HEAD_CONSENT
    assert "rigs that dial in" in said
    assert "accept UDP from any source" in said
    assert "CPU cores and RAM, no card" in said


@pytest.mark.parametrize(
    ("consent", "pin", "lend", "named"),
    [
        (False, _pin(), {}, False),
        (True, None, {}, False),
        (True, _pin(hub_head=False), {}, False),
        (True, _pin(image=None), {}, False),
        (True, _pin(), {"roles": ("worker",), "cards": None}, False),
        (True, _pin(), {}, True),
    ],
)
def test_the_hello_names_hub_head_only_with_the_consent_on_a_build_that_can(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    consent: bool,
    pin: llamacpp.Pin | None,
    lend: dict[str, Any],
    named: bool,
) -> None:
    monkeypatch.setattr(llamacpp, "RING", pin)
    share = _share(tmp_path, hub_head=consent, **lend)
    offered = session.offer(
        share, fakes.inventory(tmp_path), (fakes.LAN_ADDRESS,), (), fakes.report()
    )
    assert (hubwire.FEATURE_HUB_HEAD in offered.features) is named
    assert offered.features == session.named_features(share, session.rig_builds(share))
    assert hubwire.FEATURE_HUB_HEAD not in session.FEATURES
    assert hubwire.FEATURE_HUB_HEAD not in session.NATIVE_FEATURES


def test_the_upstream_pin_heads_for_no_hub() -> None:
    assert llamacpp.UPSTREAM.hub_head is False
    assert llamacpp.RING is None  # shipped empty: no rig names the feature
    upstream = session.RigBuild(
        wire=session._wire(llamacpp.UPSTREAM), pin=llamacpp.UPSTREAM, image="x:y"
    )
    assert not session.hub_head_build(upstream)
    native = session.RigBuild(wire=session._wire(_pin()), pin=_pin())
    assert not session.hub_head_build(native)  # no image: no output container


def test_share_turns_the_consent_on_and_says_what_it_allows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from mcgyvr import cli

    monkeypatch.setenv("MCGYVR_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("MCGYVR_DATA", str(tmp_path / "data"))
    assert cli.main(["rig", "share", "--hub-head"]) == 0
    assert sharing.load().hub_head is True
    said = capsys.readouterr().out
    # the ring pin ships empty: the consent is kept, and the role is not offered
    assert "hub head: allowed" not in said
    assert f"hub head: consent given ({sharing.HUB_HEAD_CONSENT})" in said
    assert "no build this rig offers can run the role yet" in said
    # a rig that offers the head role on a build that can: allowed
    monkeypatch.setattr(llamacpp, "RING", _pin())
    models = tmp_path / "models"
    models.mkdir()
    asked = ["rig", "share", "--on", "--image", "engine:rpc", "--ring-image", MIRROR]
    asked += ["--roles", "head", "--models", str(models)]
    assert cli.main(asked) == 0
    assert f"hub head: allowed: {sharing.HUB_HEAD_CONSENT}" in capsys.readouterr().out
    assert cli.main(["rig", "share", "--no-hub-head"]) == 0
    assert sharing.load().hub_head is False
    assert "hub head" not in capsys.readouterr().out
    assert "hub_head" not in sharing.as_data(sharing.load())


# --- the session: a fixture rig that lends no card and gave the consent --------


def _make(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pin: llamacpp.Pin, **lend: Any
) -> fakes.Pool:
    monkeypatch.setattr(llamacpp, "RING", pin)
    made = fakes.make_pool(tmp_path, **{**HUB_HEAD_LEND, **lend})
    # three peers, one heard in the fake's transfer counts: none is lost here
    made.sessions.timing = dataclasses.replace(made.sessions.timing, peer_lost_s=60.0)
    made.docker.logs_of = {"head": WAVES_LINE.format(4)}
    return made


@pytest.fixture
def pool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[fakes.Pool]:
    made = _make(tmp_path, monkeypatch, _pin())
    yield made
    made.sessions.close()


def _peers(count: int = 3) -> list[dict[str, Any]]:
    return [
        {
            "rig_id": f"rig-w{i}",
            "public_key": KEYS[i],
            "endpoints": [{"host": f"192.0.2.{20 + i}", "port": 51820, "kind": "lan"}],
            "allowed_ips": [f"{WORKERS[i]}/32"],
        }
        for i in range(count)
    ]


def _up(pool: fakes.Pool, count: int = 3) -> None:
    fakes.prepared(pool, role="head")
    pool.up("t1", **fakes.tunnel_up_body(peers=_peers(count)))


def _hub_start(**changes: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "session_id": "s1",
        "model": {"name": fakes.MODEL},
        "ctx": 1024,
        "devices": [{"kind": "rpc", "host": h, "port": 50052} for h in WORKERS],
        "tensor_split": [9, 5, 3],
        "n_gpu_layers": 999,
        "slots": 32,
        "runtime_id": llamacpp.RING_ID,
        "ring": False,
        "output_local": True,
        "waves": 4,
        "ubatch": 32,
    }
    body.update(changes)
    return body


def _start(pool: fakes.Pool, **changes: Any) -> dict[str, Any] | None:
    return pool.ask("head_start", "h1", **_hub_start(**changes))


def _failed(pool: fakes.Pool) -> dict[str, Any]:
    pool.wait_for("session_status", "failed")
    (failed,) = [
        f for f in pool.box.of_type("session_status") if f["body"]["state"] == "failed"
    ]
    body: dict[str, Any] = failed["body"]
    return body


def _name(part: str) -> str:
    return pooled.container_name("s1", part)


def _lockdown(memory_mb: int, pids: int) -> list[str]:
    return [
        "--user",
        "1000:1000",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges=true",
        "--security-opt",
        f"seccomp={pooled.SECCOMP_PROFILE}",
        "--read-only",
        "--tmpfs",
        "/tmp:rw,nosuid,nodev,noexec,size=64m",
        "--ipc",
        "private",
        "--pids-limit",
        str(pids),
        "--memory",
        f"{memory_mb}m",
        "--memory-swap",
        f"{memory_mb}m",
        "--env",
        "HOME=/tmp",
        "--env",
        "CUDA_DEVICE_ORDER=PCI_BUS_ID",
    ]


def _labels(part: str) -> list[str]:
    import os

    return [
        "--label",
        "mcgyvr.pool=1",
        "--label",
        "mcgyvr.pool.session=s1",
        "--label",
        f"mcgyvr.pool.part={part}",
        "--label",
        f"mcgyvr.pool.agent={os.getpid()}",
    ]


def _output_argv(threads: int, memory_mb: int) -> list[str]:
    return [
        "run",
        "--detach",
        "--name",
        _name("output"),
        *_labels("output"),
        "--network",
        f"container:{_name('tunnel')}",
        *_lockdown(memory_mb, 256),
        "--cpus",
        str(threads),
        "--entrypoint",
        "/bin/sh",
        MIRROR,
        "-c",
        pooled.GUARD_SCRIPT,
        "mcgyvr-guard",
        RING_WORKER,
        "-H",
        "127.0.0.1",
        "-p",
        "50052",
        "-d",
        "CPU",
        "-t",
        str(threads),
    ]


def _head_argv(
    tmp_path: Path, *, slots: int, ub: int, waves: int, memory_mb: int
) -> list[str]:
    return [
        "run",
        "--detach",
        "--name",
        _name("head"),
        *_labels("head"),
        "--network",
        f"container:{_name('tunnel')}",
        *_lockdown(memory_mb, 512),
        "--env",
        "GGML_RPC_STAR_ONLY=1",
        "--env",
        f"LLAMA_WAVE_DISPATCH={waves}",
        "--cpus",
        "1",
        "--volume",
        f"{tmp_path}:/models:ro",
        "--entrypoint",
        "/bin/sh",
        MIRROR,
        "-c",
        pooled.GUARD_SCRIPT,
        "mcgyvr-guard",
        RING_HEAD,
        "-m",
        f"/models/dense/{fakes.MODEL}",
        "--alias",
        fakes.MODEL,
        "-ngl",
        "999",
        "-sm",
        "layer",
        "-np",
        str(slots),
        "-c",
        str(slots * 1024),
        "--fit",
        "off",
        "-fa",
        "on",
        "-ctk",
        "q8_0",
        "-ctv",
        "q8_0",
        "-ub",
        str(ub),
        "--host",
        "203.0.113.2",
        "--port",
        "8080",
        "--threads",
        "1",
        "--rpc",
        "198.51.100.1:50052,198.51.100.3:50052,198.51.100.4:50052,127.0.0.1:50052",
        "-dev",
        "RPC0,RPC1,RPC2,RPC3",
        "-ts",
        "9,5,3,0",
        "--output-dev",
        "RPC3",
    ]


@pytest.mark.parametrize(("slots", "ub"), [(32, 32), (64, 16)])
def test_a_hub_head_starts_its_output_worker_then_its_head_as_golden(
    pool: fakes.Pool, tmp_path: Path, slots: int, ub: int
) -> None:
    _up(pool)
    answer = _start(pool, slots=slots, ubatch=ub)
    assert answer is not None and answer["type"] == "ack", answer
    pool.wait_for("session_status", "ready")
    started = [c.labels["mcgyvr.pool.part"] for c in pool.docker.containers_ever]
    assert started == ["tunnel", "output", "head"]
    output, head = pool.docker.containers_ever[1:]
    # 4 cores lent: 3 compute the output layer, 1 is the head's; 8 GiB split
    assert output.argv == _output_argv(threads=3, memory_mb=4096)
    assert head.argv == _head_argv(
        tmp_path, slots=slots, ub=ub, waves=4, memory_mb=4096
    )
    # the output worker listened on the namespace's loopback before the head
    listened = [
        args
        for _, script, args in pool.docker.scripts
        if script == pooled.LISTENING_SCRIPT
    ]
    assert listened and set(listened) == {("127.0.0.1", "50052")}
    # the tunnel is opened to the remote workers alone; the loopback needs no rule
    (opened,) = [a for _, s, a in pool.docker.scripts if s == pooled.OPEN_HEAD_SCRIPT]
    assert opened[2:] == tuple(w for h in WORKERS for w in (h, "50052"))


def test_a_hub_head_without_waves_runs_no_wave_switch_and_its_default_ubatch(
    pool: fakes.Pool,
) -> None:
    _up(pool)
    pool.docker.logs_of = {}
    body = _hub_start(slots=8)
    del body["waves"], body["ubatch"]
    answer = pool.ask("head_start", "h1", **body)
    assert answer is not None and answer["type"] == "ack", answer
    pool.wait_for("session_status", "ready")
    argv = pool.docker.containers[_name("head")].argv
    assert not any(pooled.WAVE_DISPATCH_ENV in word for word in argv)
    assert argv[argv.index("-ub") + 1] == str(pooled.HEAD_UBATCH)
    assert argv[argv.index("--output-dev") + 1] == "RPC3"


# --- refusals ----------------------------------------------------------------------


def test_a_cardless_rig_without_the_consent_refuses_rpc_devices_as_today(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = _make(tmp_path, monkeypatch, _pin(), hub_head=False)
    try:
        _up(made)
        # output_local, waves and ubatch are not read, nor slots above 16
        many = made.ask("head_start", "h0", **_hub_start(slots=32))
        assert many is not None
        assert many["body"]["code"] == protocol.ErrorCode.BAD_MESSAGE
        answer = _start(made, slots=8)
        assert answer is not None and answer["type"] == "error", answer
        assert answer["body"]["code"] == SessionCode.NOT_CAPABLE
        assert "a rig that lends no card heads whole models only" in str(answer)
        assert made.docker.runs() == [_name("tunnel")]
    finally:
        made.sessions.close()


def test_a_consent_taken_back_after_the_prepare_refuses_the_hub_head(
    pool: fakes.Pool, tmp_path: Path
) -> None:
    _up(pool)
    machine = pool.sessions.machine
    pool.sessions.machine = dataclasses.replace(
        machine, sharing=lambda: _share(tmp_path, hub_head=False)
    )
    answer = _start(pool)
    assert answer is not None and answer["type"] == "error", answer
    assert answer["body"]["code"] == SessionCode.NOT_CAPABLE
    assert "gives no consent" in answer["body"]["message"]
    assert pool.docker.runs() == [_name("tunnel")]


@pytest.mark.parametrize(
    "changes",
    [{"runtime_id": llamacpp.IMAGE_ID}, {"runtime_id": None}],
)
def test_a_build_that_cannot_head_for_the_hub_refuses_as_not_capable(
    pool: fakes.Pool, changes: dict[str, Any]
) -> None:
    _up(pool)
    body = _hub_start(**changes)
    if body["runtime_id"] is None:
        del body["runtime_id"]
    answer = pool.ask("head_start", "h1", **body)
    assert answer is not None and answer["type"] == "error", answer
    assert answer["body"]["code"] == SessionCode.NOT_CAPABLE
    assert "cannot put the output layer on the loopback" in answer["body"]["message"]
    assert pool.docker.runs() == [_name("tunnel")]


@pytest.mark.parametrize(
    ("changes", "says"),
    [
        ({"ring": True}, "runs star only"),
        ({"ring": None}, "runs star only"),
        (
            {
                "devices": [
                    {"kind": "local", "card_index": 0},
                    {"kind": "rpc", "host": WORKERS[0], "port": 50052},
                ],
                "tensor_split": [1, 1],
            },
            "names rpc devices alone",
        ),
        (
            {
                "devices": [{"kind": "rpc", "host": "198.51.100.9", "port": 50052}],
                "tensor_split": [1],
            },
            "outside the session's tunnel",
        ),
    ],
)
def test_a_hub_head_start_of_another_shape_is_refused(
    pool: fakes.Pool, changes: dict[str, Any], says: str
) -> None:
    _up(pool)
    body = _hub_start(**changes)
    if body["ring"] is None:
        del body["ring"]
    answer = pool.ask("head_start", "h1", **body)
    assert answer is not None and answer["type"] == "error", answer
    assert answer["body"]["code"] == protocol.ErrorCode.BAD_MESSAGE
    assert says in answer["body"]["message"]


def test_a_hub_head_needs_two_cores_lent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = _make(tmp_path, monkeypatch, _pin(), cpu_cores=1)
    try:
        _up(made)
        answer = _start(made)
        assert answer is not None and answer["type"] == "error", answer
        assert answer["body"]["code"] == SessionCode.NOT_CAPABLE
        assert "at least 2 cores" in answer["body"]["message"]
    finally:
        made.sessions.close()


def test_a_hub_head_whose_lend_leaves_the_output_no_core_is_refused(
    pool: fakes.Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    # the lending floor is two cores, so a lend of one is never lent at all
    # (above); should the floor fall, one core still heads no hub head
    assert hubwire.LEND_FLOOR_CORES == 2
    monkeypatch.setattr(sharing.Sharing, "head_limits", lambda self, report: (8192, 1))
    _up(pool)
    answer = _start(pool)
    assert answer is not None and answer["type"] == "error", answer
    assert answer["body"]["code"] == SessionCode.NOT_CAPABLE
    assert "at least 2 cores" in answer["body"]["message"]


@pytest.mark.parametrize(
    "changes", [{"waves": 4}, {"ubatch": 32}, {"slots": 17}, {"slots": 64}]
)
def test_waves_a_micro_batch_or_many_slots_come_with_the_output_on_the_loopback(
    pool: fakes.Pool, changes: dict[str, Any]
) -> None:
    _up(pool)
    body = {**_hub_start(slots=8, output_local=False), **changes}
    for name in ("waves", "ubatch"):
        if name not in changes:
            del body[name]
    answer = pool.ask("head_start", "h1", **body)
    assert answer is not None and answer["type"] == "error", answer
    assert answer["body"]["code"] == protocol.ErrorCode.BAD_MESSAGE
    assert "are for a head whose output is on its loopback" in str(answer)


def test_a_listen_peer_beside_a_ring_link_is_refused_on_the_wire(
    pool: fakes.Pool,
) -> None:
    fakes.prepared(pool, role="head")
    (peer,) = _peers(1)
    peer.update(endpoints=[], listen=True, ring={"dial_ports": [50052]})
    answer = pool.ask("tunnel_up", "t1", **fakes.tunnel_up_body(peers=[peer]))
    assert answer is not None and answer["type"] == "error", answer
    assert answer["body"]["code"] == protocol.ErrorCode.BAD_MESSAGE
    assert "listen" in answer["body"]["message"]


# --- the output worker and the waves, failing ------------------------------------


def test_an_output_worker_that_ends_while_starting_fails_the_start_before_the_head(
    pool: fakes.Pool,
) -> None:
    pool.docker.exits_on_start = {"output"}
    _up(pool)
    assert _start(pool) is not None
    failed = _failed(pool)
    assert failed["error_code"] == SessionCode.START_FAILED
    assert "the output worker ended while starting" in failed["log_excerpt"]
    assert _name("head") not in pool.docker.runs()
    pool.settle()
    assert pool.docker.of_session("s1") == []


def test_an_output_worker_that_never_listens_fails_the_start(pool: fakes.Pool) -> None:
    _up(pool)
    pool.docker.listening = False
    assert _start(pool) is not None
    failed = _failed(pool)
    assert failed["error_code"] == SessionCode.START_FAILED
    assert "the output worker did not listen in time" in failed["log_excerpt"]
    assert _name("head") not in pool.docker.runs()
    pool.settle()
    assert pool.docker.of_session("s1") == []


@pytest.mark.parametrize(
    ("said", "why"),
    [
        ("engine said: loaded\n", "did not turn on the 4 waves"),
        (WAVES_LINE.format(2), "runs 2 waves, not the 4"),
        (
            WAVES_LINE.format(4)
            + "W srv  load_model: wave dispatch: a local device takes its input "
            "from an RPC device, so each decode waits\n",
            "do not overlap",
        ),
        ("wave dispatch enabled with four disjoint-slot waves\n", "did not turn on"),
        ("wave dispatch enabled with 4 slots in all\n", "did not turn on"),
        (WAVES_LINE.format(4) + WAVES_LINE.format(2), "runs 2 waves, not the 4"),
    ],
)
def test_a_head_asked_for_waves_it_did_not_turn_on_fails_its_start(
    pool: fakes.Pool, said: str, why: str
) -> None:
    pool.docker.logs_of = {"head": said}
    _up(pool)
    assert _start(pool) is not None
    failed = _failed(pool)
    assert failed["error_code"] == SessionCode.START_FAILED
    assert "waves: the head" in failed["log_excerpt"]
    assert why in failed["log_excerpt"]
    assert pool.warmed == []  # never warmed, never ready
    assert not [
        f for f in pool.box.of_type("session_status") if f["body"]["state"] == "ready"
    ]
    pool.settle()
    assert pool.docker.of_session("s1") == []


@pytest.mark.parametrize("part", ["output", "head"])
def test_an_output_worker_that_dies_mid_session_ends_it_as_a_lost_head_does(
    pool: fakes.Pool, part: str
) -> None:
    _up(pool)
    assert _start(pool) is not None
    pool.wait_for("session_status", "ready")
    pool.docker.containers[_name(part)].state = "exited"
    failed = _failed(pool)
    assert failed["error_code"] == SessionCode.UPSTREAM_FAILED
    assert f"{part}: the container ended" in failed["log_excerpt"]
    pool.settle()
    assert pool.docker.of_session("s1") == []


@pytest.mark.parametrize("when", ["loading", "warming"])
def test_an_output_worker_that_ends_while_the_head_loads_fails_the_start(
    pool: fakes.Pool, when: str
) -> None:
    _up(pool)
    if when == "loading":
        pool.health[:] = ["loading"]

        def gone(port: int, ctx: int) -> bool:
            raise AssertionError("not warmed")

    else:
        ended = {"done": False}

        def gone(port: int, ctx: int) -> bool:
            pool.docker.containers[_name("output")].state = "exited"
            time.sleep(0.2)
            ended["done"] = True
            return True

    pool.warm_with = gone
    assert _start(pool) is not None
    if when == "loading":
        deadline = time.monotonic() + 5.0
        while _name("head") not in pool.docker.containers:
            assert time.monotonic() < deadline
            time.sleep(0.005)
        pool.docker.containers[_name("output")].state = "exited"
    failed = _failed(pool)
    assert failed["error_code"] == SessionCode.START_FAILED
    assert "the output worker ended while the head" in failed["log_excerpt"]


def test_a_stopped_hub_head_removes_its_output_worker(pool: fakes.Pool) -> None:
    _up(pool)
    assert _start(pool) is not None
    pool.wait_for("session_status", "ready")
    assert pool.ask("session_stop", "x1", session_id="s1") is not None
    pool.wait_for("session_status", "stopped")
    pool.settle()
    assert pool.docker.of_session("s1") == []
    # teardown's one call, newest first (each part was removed alone before it ran)
    (removed, *_) = [
        list(a) for verb, a in pool.docker.calls if verb == "rm" and len(a) > 1
    ]
    assert removed.index(_name("head")) < removed.index(_name("output"))
    assert removed.index(_name("output")) < removed.index(_name("tunnel"))


# --- what the consent leaves alone -----------------------------------------------


@pytest.mark.parametrize("ring", [True, None])
def test_a_ring_session_on_a_rig_that_names_hub_head_gets_none_of_its_parts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ring: bool | None
) -> None:
    monkeypatch.setattr(llamacpp, "RING", _pin())
    made = fakes.make_pool(tmp_path, ring_image=MIRROR, hub_head=True)
    try:
        share = made.sessions.machine.sharing()
        assert hubwire.FEATURE_HUB_HEAD in session.named_features(
            share, session.rig_builds(share)
        )
        fakes.prepared(made, role="head")
        made.up("t1", **fakes.tunnel_up_body())
        body: dict[str, Any] = {
            "session_id": "s1",
            "model": {"name": fakes.MODEL},
            "ctx": 4096,
            "devices": [{"kind": "rpc", "host": fakes.PEER, "port": 50052}],
            "tensor_split": [1],
            "runtime_id": llamacpp.RING_ID,
        }
        if ring is not None:
            body["ring"] = ring
        answer = made.ask("head_start", "h1", **body)
        assert answer is not None and answer["type"] == "ack", answer
        made.wait_for("session_status", "ready")
        argv = made.docker.containers[_name("head")].argv
        assert made.docker.runs() == [_name("tunnel"), _name("head")]
        assert not any(
            word.startswith((pooled.WAVE_DISPATCH_ENV, pooled.STAR_ONLY_ENV))
            for word in argv
        )
        assert "--output-dev" not in argv
        assert argv[argv.index("-ub") + 1] == str(pooled.HEAD_UBATCH)
        assert argv[argv.index("--rpc") + 1] == f"{fakes.PEER}:50052"
    finally:
        made.sessions.close()


def test_a_head_spec_left_at_its_defaults_starts_as_it_always_did() -> None:
    spec = pooled.HeadSpec(
        session_id="s1",
        image="engine:rpc",
        binary="/app/llama-server",
        gpus=(0,),
        models_dir=Path("/m"),
        model="m.gguf",
        name="m.gguf",
        ctx=4096,
        n_gpu_layers=999,
        devices=("CUDA0", "RPC0"),
        tensor_split=(1, 1),
        rpc=("10.0.0.3:50052",),
        bind="10.0.0.2",
        memory_mb=1024,
    )
    owner = pooled.Owner(uid=1000, gid=1000, agent_pid=1)
    argv = pooled.head_argv(spec, owner)
    assert argv[argv.index("-ub") + 1] == "512"
    assert argv[-2:] == ["-ts", "1,1"]
    assert not any("WAVE" in word for word in argv)
    hub = dataclasses.replace(spec, ubatch=16, output_dev="RPC1", waves=4)
    with_hub = pooled.head_argv(hub, owner)
    assert with_hub[-2:] == ["--output-dev", "RPC1"]
    assert "LLAMA_WAVE_DISPATCH=4" in with_hub


# --- where the tunnel port is published: as today, whatever the consent ------------


NAT = "203.0.113.77"  # a public address no interface of the fake machine has


@pytest.mark.parametrize("role", ["head", "worker"])
@pytest.mark.parametrize("consent", [True, False])
def test_a_named_address_the_machine_does_not_own_is_published_as_today(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, consent: bool, role: str
) -> None:
    monkeypatch.setattr(llamacpp, "RING", _pin())
    made = fakes.make_pool(
        tmp_path, ring_image=MIRROR, hub_head=consent, endpoints=(NAT,)
    )
    try:
        share = made.sessions.machine.sharing()
        named = session.named_features(share, session.rig_builds(share))
        assert (hubwire.FEATURE_HUB_HEAD in named) is consent
        prepared = fakes.prepared(made, role=role)
        assert [e["host"] for e in prepared["body"]["endpoints"]] == [NAT]
        argv = made.docker.containers[_name("tunnel")].argv
        published = [argv[i + 1] for i, w in enumerate(argv) if w == "--publish"]
        assert published[0] == f"{NAT}:51820:51820/udp"
    finally:
        made.sessions.close()


# --- review round: guards held, the lend held, frames read as prepared ----------


def test_a_hub_head_with_no_memory_lent_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = _make(tmp_path, monkeypatch, _pin(), ram_mb=0)
    try:
        _up(made)
        answer = _start(made)
        assert answer is not None and answer["type"] == "error", answer
        assert answer["body"]["code"] == SessionCode.NOT_CAPABLE
        assert "needs memory and at least 2 cores" in answer["body"]["message"]
    finally:
        made.sessions.close()


@pytest.mark.parametrize(("slots", "acked"), [(16, True), (17, False)])
def test_sixteen_slots_without_the_hub_head_fields_are_acked_on_a_consenting_rig(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, slots: int, acked: bool
) -> None:
    monkeypatch.setattr(llamacpp, "RING", _pin())
    made = fakes.make_pool(tmp_path, ring_image=MIRROR, hub_head=True)
    try:
        fakes.prepared(made, role="head")
        made.up("t1", **fakes.tunnel_up_body())
        answer = made.ask(
            "head_start",
            "h1",
            session_id="s1",
            model={"name": fakes.MODEL},
            ctx=1024,
            devices=[{"kind": "rpc", "host": fakes.PEER, "port": 50052}],
            tensor_split=[1],
            slots=slots,
        )
        assert answer is not None
        assert (answer["type"] == "ack") is acked, answer
    finally:
        made.sessions.close()


def test_an_rpc_device_at_the_tunnels_own_address_is_refused(pool: fakes.Pool) -> None:
    _up(pool)
    devices = [{"kind": "rpc", "host": fakes.SELF, "port": 50052}]
    answer = _start(pool, devices=devices, tensor_split=[1])
    assert answer is not None and answer["type"] == "error", answer
    assert "outside the session's tunnel" in answer["body"]["message"]


def test_the_tunnels_own_address_is_refused_even_by_a_plan_that_held_it(
    pool: fakes.Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    # `tunnel.plan` refuses a peer allowed this rig's own address, so no plan
    # holds it; should one, the head still never dials itself
    from mcgyvr.rig import tunnel

    _up(pool)
    monkeypatch.setattr(tunnel.TunnelPlan, "peer_of", lambda self, host: self.peers[0])
    devices = [{"kind": "rpc", "host": fakes.SELF, "port": 50052}]
    answer = _start(pool, devices=devices, tensor_split=[1])
    assert answer is not None and answer["type"] == "error", answer
    assert "outside the session's tunnel" in answer["body"]["message"]


def test_a_stop_while_the_output_worker_starts_ends_the_session_at_once(
    pool: fakes.Pool,
) -> None:
    pool.sessions.timing = dataclasses.replace(pool.sessions.timing, start_s=60.0)
    pool.docker.listening = False
    _up(pool)
    assert _start(pool) is not None
    deadline = time.monotonic() + 5.0
    while _name("output") not in pool.docker.containers:
        assert time.monotonic() < deadline
        time.sleep(0.005)
    asked = time.monotonic()
    assert pool.ask("session_stop", "x1", session_id="s1") is not None
    pool.wait_for("session_status", "stopped")
    assert time.monotonic() - asked < 5.0  # not the 60 s the start may take
    assert _name("head") not in pool.docker.runs()
    pool.settle()
    assert pool.docker.of_session("s1") == []


@pytest.mark.parametrize(("before", "ready"), [(0, True), (6000, False)])
def test_the_wave_line_is_read_from_the_heads_last_lines_only(
    pool: fakes.Pool, before: int, ready: bool
) -> None:
    # the wave line, then `before` more lines: past the tail it is not seen
    filler = "".join(f"0.01.000.000 I srv  line {i}\n" for i in range(before))
    pool.docker.logs_of = {"head": WAVES_LINE.format(4) + filler}
    assert session.HUB_HEAD_LOG_LINES == 5000
    _up(pool)
    assert _start(pool) is not None
    if ready:
        pool.wait_for("session_status", "ready")
    else:
        failed = _failed(pool)
        assert "did not turn on the 4 waves" in failed["log_excerpt"]


@pytest.mark.parametrize("ngl", [0, 6])
def test_a_hub_head_that_would_keep_a_layer_on_its_own_cores_is_refused(
    pool: fakes.Pool, ngl: int
) -> None:
    _up(pool)
    answer = _start(pool, n_gpu_layers=ngl)
    assert answer is not None and answer["type"] == "error", answer
    assert answer["body"]["code"] == protocol.ErrorCode.BAD_MESSAGE
    assert "keeps no layer on its own cores (999 or more)" in answer["body"]["message"]


@pytest.mark.parametrize(("ngl", "acked"), [(36, False), (37, True)])
def test_a_hub_head_of_a_known_model_puts_every_layer_and_the_output_on_rpc(
    pool: fakes.Pool, tmp_path: Path, ngl: int, acked: bool
) -> None:
    held = fakes.inventory(tmp_path)
    known = dataclasses.replace(held.models[0], n_layers=36)
    pool.sessions.machine = dataclasses.replace(
        pool.sessions.machine,
        inventory=lambda: dataclasses.replace(held, models=(known,)),
    )
    _up(pool)
    answer = _start(pool, n_gpu_layers=ngl)
    assert answer is not None and (answer["type"] == "ack") is acked, answer


def test_a_hub_head_runs_star_only_on_a_build_whose_wire_names_no_ring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = _make(tmp_path, monkeypatch, _pin(ring=False))
    try:
        _up(made)
        assert _start(made) is not None
        made.wait_for("session_status", "ready")
        argv = made.docker.containers[_name("head")].argv
        assert f"{pooled.STAR_ONLY_ENV}=1" in argv
    finally:
        made.sessions.close()


def test_a_prepare_with_the_consent_off_asks_for_no_builds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = _make(tmp_path, monkeypatch, _pin(), hub_head=False)
    asked: list[Any] = []
    builds = session.rig_builds

    def counted(share: Any) -> Any:
        asked.append(share)
        return builds(share)

    monkeypatch.setattr(session, "rig_builds", counted)
    try:
        fakes.prepared(made, role="head")
        assert asked == []
    finally:
        made.sessions.close()


def _carded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, consent: bool) -> Any:
    monkeypatch.setattr(llamacpp, "RING", _pin())
    made = fakes.make_pool(tmp_path, ring_image=MIRROR, hub_head=consent)
    made.docker.logs_of = {"head": WAVES_LINE.format(4)}
    return made


def _turn(made: fakes.Pool, tmp_path: Path, consent: bool) -> None:
    machine = made.sessions.machine
    made.sessions.machine = dataclasses.replace(
        machine,
        sharing=lambda: fakes.sharing(tmp_path, ring_image=MIRROR, hub_head=consent),
    )


def test_a_consent_given_after_the_prepare_reads_the_session_as_prepared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = _carded(tmp_path, monkeypatch, consent=False)
    try:
        fakes.prepared(made, role="head")
        made.up("t1", **fakes.tunnel_up_body())
        _turn(made, tmp_path, consent=True)
        body = _hub_start(
            devices=[{"kind": "rpc", "host": fakes.PEER, "port": 50052}],
            tensor_split=[1],
            slots=8,
        )
        # read without the hub-head fields, as the session was prepared: a head
        first = made.ask("head_start", "h1", **body)
        assert first is not None and first["type"] == "ack", first
        # the hub's retry of the same start gets the same answer
        again = made.ask("head_start", "h2", **body)
        assert again is not None and again["type"] == "ack", again
        made.wait_for("session_status", "ready")
        assert made.docker.runs() == [_name("tunnel"), _name("head")]
    finally:
        made.sessions.close()


def test_a_consent_taken_back_after_the_prepare_refuses_every_retry(
    pool: fakes.Pool, tmp_path: Path
) -> None:
    _up(pool)
    pool.sessions.machine = dataclasses.replace(
        pool.sessions.machine, sharing=lambda: _share(tmp_path, hub_head=False)
    )
    for message_id in ("h1", "h2"):
        answer = pool.ask("head_start", message_id, **_hub_start())
        assert answer is not None and answer["type"] == "error", answer
        assert answer["body"]["code"] == SessionCode.NOT_CAPABLE
    assert pool.docker.runs() == [_name("tunnel")]


def _second(pool: fakes.Pool, sid: str) -> dict[str, Any] | None:
    """Prepare, bring up and start another hub-head session on the same rig."""
    assert pool.ask("session_prepare", f"p-{sid}", session_id=sid, role="head") is None
    deadline = time.monotonic() + 5.0
    while True:
        said = [
            f
            for f in pool.box.of_type("session_prepared")
            if f["body"]["session_id"] == sid
        ]
        if said:
            break
        assert time.monotonic() < deadline, pool.sessions.state_of(sid)
        time.sleep(0.005)
    prepared = said[-1]
    port = prepared["body"]["listen_port"]
    body = fakes.tunnel_up_body(session_id=sid, listen_port=port, peers=_peers())
    assert pool.ask("tunnel_up", f"t-{sid}", **body) is None
    while pool.sessions.state_of(sid)[0] != "tunnel_up":
        assert time.monotonic() < deadline, pool.sessions.state_of(sid)
        time.sleep(0.005)
    return pool.ask("head_start", f"h-{sid}", **_hub_start(session_id=sid))


def _end_first(pool: fakes.Pool, how: str) -> None:
    if how == "stop":
        assert pool.ask("session_stop", "x1", session_id="s1") is not None
        pool.wait_for("session_status", "stopped")
    else:
        pool.docker.containers[_name(how)].state = "exited"
        pool.wait_for("session_status", "failed")
    pool.settle()


@pytest.mark.parametrize("how", ["stop", "head", "output"])
def test_a_second_hub_head_waits_for_the_lend_the_first_holds(
    pool: fakes.Pool, how: str
) -> None:
    _up(pool)
    assert _start(pool) is not None
    pool.wait_for("session_status", "ready")
    second = _second(pool, "s2")
    assert second is not None and second["type"] == "error", second
    assert second["body"]["code"] == SessionCode.BUSY
    assert "held by another hub-head session" in second["body"]["message"]
    _end_first(pool, how)
    third = _second(pool, "s3")
    assert third is not None and third["type"] == "ack", third


def test_a_hub_head_whose_start_failed_half_way_gives_its_lend_back(
    pool: fakes.Pool,
) -> None:
    pool.docker.exits_on_start = {"output"}
    _up(pool)
    assert _start(pool) is not None
    _failed(pool)
    pool.settle()
    pool.docker.exits_on_start = set()
    again = _second(pool, "s2")
    assert again is not None and again["type"] == "ack", again


def test_a_native_rig_names_no_hub_head_whatever_build_it_offers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcgyvr import hostos
    from mcgyvr.rig import wgpin

    monkeypatch.setattr(hostos, "os_name", lambda: hostos.WINDOWS)
    monkeypatch.setattr(wgpin, "pinned_here", lambda: True)
    native = _share(tmp_path, launcher="native", roles=("head",))
    assert native.native_here() and "head" in native.offered_roles()
    # even a build that could run the role in a container
    could = session.RigBuild(wire=session._wire(_pin()), pin=_pin(), image=MIRROR)
    assert session.hub_head_build(could)
    assert not session.takes_hub_head(native, (could,))
    assert session.takes_hub_head(_share(tmp_path), (could,))
