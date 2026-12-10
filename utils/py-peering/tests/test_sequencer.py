"""Sequencer round timing and withdraw behavior, with a fake control plane and clock."""

import json
from ipaddress import IPv4Network, IPv6Network
from pathlib import Path
from typing import Any

import pytest

import peering
from peering import Announcement, Mux, Sequencer, Update

PFX4 = IPv4Network("184.164.224.0/24")
PFX6 = IPv6Network("2804:269c:24::/48")


class FakeControlPlane:
    class Config:
        @staticmethod
        def from_basedir(path: Any, prefixes: Any) -> None:
            return None

    def __init__(self, config: Any) -> None:
        self.calls: list[tuple[str, Any]] = []

    def deploy(self, pfx2upd: dict[Any, Update]) -> None:
        self.calls.append(("deploy", dict(pfx2upd)))

    def withdraw(self, prefix: Any = None, mux: Any = None) -> None:
        self.calls.append(("withdraw", prefix))


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def time(self) -> float:
        return self.now

    def sleep(self, secs: float) -> None:
        self.sleeps.append(secs)
        self.now += secs


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    c = FakeClock()
    monkeypatch.setattr(peering, "ControlPlane", FakeControlPlane)
    monkeypatch.setattr(peering.time, "time", c.time)
    monkeypatch.setattr(peering.time, "sleep", c.sleep)
    return c


def make(tmp_path: Path, nrounds: int = 1, **kw: Any) -> Sequencer:
    ann = Update(announce=[Announcement(muxes={Mux.vtrmiamitest})])
    cfg: dict[str, Any] = {
        "description": "test",
        "basedir": tmp_path,
        "outdir": tmp_path / "out",
        "prefixes": [PFX4, PFX6],
        "round_duration": 600,
        "withdraw_every_round": True,
        "withdraw_duration": 30,
        "updates": [ann] * (2 * nrounds),
    }
    cfg.update(kw)
    return Sequencer(Sequencer.Config(**cfg))


def callback(clock: FakeClock, duration: float, seen: list[Any]):
    def func(pfx2upd: Any, outdir: Path, data: Any) -> dict[str, float]:
        seen.append((clock.now, set(pfx2upd), outdir.name))
        clock.now += duration
        return {"done": clock.now}

    return Sequencer.RoundCallback(name="cb", func=func, data=None)


def deploys_withdrawing_all(seq: Sequencer) -> int:
    return sum(
        1
        for op, arg in seq.control_plane.calls  # type: ignore[attr-defined]
        if op == "deploy" and all(u.withdraw == set(Mux) for u in arg.values())
    )


def test_convergence_wait_defaults_to_15_minutes(tmp_path: Path, clock: FakeClock) -> None:
    assert make(tmp_path).config.convergence_wait == 900


def test_callbacks_run_after_convergence_wait(tmp_path: Path, clock: FakeClock) -> None:
    seen: list[Any] = []
    seq = make(tmp_path, convergence_wait=120)
    seq.run([callback(clock, 10, seen)])
    ((t_cb, pfxs, outdir),) = seen
    ts = json.loads((tmp_path / "out/round0/timestamps.json").read_text())
    assert t_cb - ts["deploy-pfx2ann"] == 120
    assert pfxs == {PFX4, PFX6} and outdir == "round0"
    assert ts["convergence-end"] - ts["convergence-start"] == 120


def test_round_lasts_round_duration_from_deploy(tmp_path: Path, clock: FakeClock) -> None:
    seq = make(tmp_path, convergence_wait=100, round_duration=600)
    seq.run([callback(clock, 50, [])])
    ts = json.loads((tmp_path / "out/round0/timestamps.json").read_text())
    assert ts["round-end"] - ts["deploy-pfx2ann"] == 600


def test_long_callback_does_not_extend_round(tmp_path: Path, clock: FakeClock) -> None:
    seq = make(tmp_path, convergence_wait=0, round_duration=600)
    seq.run([callback(clock, 900, [])])
    ts = json.loads((tmp_path / "out/round0/timestamps.json").read_text())
    assert ts["round-end"] - ts["deploy-pfx2ann"] == 900


def test_min_round_wait_is_a_lower_bound(tmp_path: Path, clock: FakeClock) -> None:
    seq = make(tmp_path, convergence_wait=0, round_duration=10)
    seq.run([callback(clock, 5, [])])
    ts = json.loads((tmp_path / "out/round0/timestamps.json").read_text())
    assert ts["round-end"] - ts["deploy-pfx2ann"] == peering.MIN_ROUND_WAIT


def test_withdraws_before_and_after(tmp_path: Path, clock: FakeClock) -> None:
    seq = make(tmp_path, nrounds=2, convergence_wait=0)
    seq.run([callback(clock, 1, [])])
    calls = seq.control_plane.calls  # type: ignore[attr-defined]
    assert calls[0][0] == "deploy" and set(calls[0][1]) == {PFX4, PFX6}
    assert deploys_withdrawing_all(seq) == 2
    assert [op for op, _ in calls].count("withdraw") == 2  # withdraw_every_round
    assert (tmp_path / "out/round1/announcements.json").exists()


@pytest.mark.parametrize("exc", [RuntimeError("boom"), KeyboardInterrupt()])
def test_round_failure_withdraws_and_propagates(
    tmp_path: Path, clock: FakeClock, exc: BaseException
) -> None:
    def func(pfx2upd: Any, outdir: Path, data: Any) -> dict[str, float]:
        raise exc

    seq = make(tmp_path, nrounds=2, convergence_wait=0)
    with pytest.raises(type(exc)):
        seq.run([Sequencer.RoundCallback(name="cb", func=func, data=None)])
    assert seq.control_plane.calls[-1][0] == "deploy"  # type: ignore[attr-defined]
    assert deploys_withdrawing_all(seq) == 2


def test_failed_round_keeps_its_timestamps(tmp_path: Path, clock: FakeClock) -> None:
    def func(pfx2upd: Any, outdir: Path, data: Any) -> dict[str, float]:
        raise RuntimeError("boom")

    seq = make(tmp_path, convergence_wait=0)
    with pytest.raises(RuntimeError):
        seq.run([Sequencer.RoundCallback(name="cb", func=func, data=None)])
    ts = json.loads((tmp_path / "out/round0/timestamps.json").read_text())
    assert "convergence-end" in ts and "round-end" not in ts


def test_failed_initial_withdrawal_is_retried(tmp_path: Path, clock: FakeClock) -> None:
    seq = make(tmp_path)
    deploy = seq.control_plane.deploy
    calls = []

    def flaky(pfx2upd: Any) -> None:
        calls.append(pfx2upd)
        if len(calls) == 1:
            raise RuntimeError("BIRD rejected the configuration")
        deploy(pfx2upd)

    seq.control_plane.deploy = flaky  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        seq.run([callback(clock, 1, [])])
    assert len(calls) == 2  # the initial withdrawal, then the cleanup one
