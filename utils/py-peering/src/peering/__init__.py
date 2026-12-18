from __future__ import annotations

import enum
import ipaddress
import itertools
import json
import logging
import pathlib
import re
import socket
import subprocess
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from functools import cached_property, lru_cache
from ipaddress import (
    IPv4Address,
    IPv4Interface,
    IPv4Network,
    IPv6Address,
    IPv6Interface,
    IPv6Network,
)
from typing import Any, Literal, Self, assert_never, overload

from pydantic import BaseModel, Field, field_validator
from pyroute2 import IPRoute  # pyright: ignore

logger = logging.getLogger(__name__)

BASE_TABLE_NUM = 14000
MIN_ROUND_WAIT = 300
"""Lower bound round duration (seconds from deploy)"""

type IPAddress = IPv4Address | IPv6Address
type IPInterface = IPv4Interface | IPv6Interface
type IPNetwork = IPv4Network | IPv6Network


class Mux(enum.StrEnum):
    amsterdam01 = "amsterdam01"
    cfuseast1 = "cfuseast1"
    clemson01 = "clemson01"
    grnet01 = "grnet01"
    isi01 = "isi01"
    neu01 = "neu01"
    saopaulo01 = "saopaulo01"
    seattle01 = "seattle01"
    ufmg01 = "ufmg01"
    utah01 = "utah01"
    uw01 = "uw01"
    wisc01 = "wisc01"
    vtramsterdam = "vtramsterdam"
    vtratlanta = "vtratlanta"
    vtrbangalore = "vtrbangalore"
    vtrchicago = "vtrchicago"
    vtrdallas = "vtrdallas"
    vtrdelhi = "vtrdelhi"
    vtrfrankfurt = "vtrfrankfurt"
    vtrhonolulu = "vtrhonolulu"
    vtrjohannesburg = "vtrjohannesburg"
    vtrlondon = "vtrlondon"
    vtrlosangelas = "vtrlosangelas"
    vtrmadrid = "vtrmadrid"
    vtrmanchester = "vtrmanchester"
    vtrmelbourne = "vtrmelbourne"
    vtrmexico = "vtrmexico"
    vtrmiami = "vtrmiami"
    vtrmiamitest = "vtrmiamitest"
    vtrmumbai = "vtrmumbai"
    vtrnewjersey = "vtrnewjersey"
    vtrosaka = "vtrosaka"
    vtrparis = "vtrparis"
    vtrsantiago = "vtrsantiago"
    vtrsaopaulo = "vtrsaopaulo"
    vtrseattle = "vtrseattle"
    vtrseoul = "vtrseoul"
    vtrsilicon = "vtrsilicon"
    vtrsingapore = "vtrsingapore"
    vtrstockholm = "vtrstockholm"
    vtrsydney = "vtrsydney"
    vtrtelaviv = "vtrtelaviv"
    vtrtokyo = "vtrtokyo"
    vtrtoronto = "vtrtoronto"
    vtrwarsaw = "vtrwarsaw"


class Announcement(BaseModel):
    muxes: set[Mux] = Field(min_length=1)
    """List of muxes announcement will be made to"""
    peer_ids: list[int] = Field(default_factory=list[int])
    """Peer IDs to announce to (communities will be computed automatically)"""
    communities: list[tuple[int, int]] = Field(default_factory=list[tuple[int, int]], max_length=20)
    """List of communities to attach to announcement"""
    large_communities: list[tuple[int, int, int]] = Field(default_factory=list[tuple[int, int, int]], max_length=20)  # fmt: off
    """List of BGP large communities to attach to announcement"""
    prepend: list[int] = Field(default_factory=list[int], max_length=5)
    """List of ASNs to prepend to AS-path"""
    metadata: dict[str, Any] = Field(default_factory=dict[str, Any])
    """Free-form data for the caller (e.g., why the announcement was made).
    Saved with the announcement but never rendered into BIRD."""

    def is_plain(self) -> bool:
        return (
            (not self.peer_ids)
            and (not self.communities)
            and (not self.large_communities)
            and (not self.prepend)
        )


class Update(BaseModel):
    withdraw: set[Mux] = Field(default_factory=set[Mux])
    announce: list[Announcement] = Field(default_factory=list[Announcement])
    description: str | None = None

    def is_unicast(self) -> bool:
        return len(self.announce) == 1 and len(self.announce[0].muxes) == 1

    def find_egress_mux(self, egress_priority: Sequence[Mux]) -> Mux:
        """Get the preferred egress mux for the update.

        Plain announcements are preferred over annotated announcements, and the
        caller-provided priority list breaks ties.
        """
        assert self.announce

        announcing: set[Mux] = set()
        announcing_plain: set[Mux] = set()
        for ann in self.announce:
            announcing.update(ann.muxes)
            if ann.is_plain():
                announcing_plain.update(ann.muxes)

        assert not (self.withdraw & announcing)

        # We give higher priority to muxes in egress_priority; then
        # prefer muxes making plain announcements over muxes making
        # annotated announcements:
        for mux in egress_priority:
            if mux in announcing_plain:
                return mux
        for mux in egress_priority:
            if mux in announcing:
                return mux
        if announcing_plain:
            return next(iter(announcing_plain))
        return next(iter(announcing))


class DataPlane:
    def __init__(self, basedir: pathlib.Path, base_table_num: int = BASE_TABLE_NUM) -> None:
        target = basedir / "configs/openvpn/amsterdam01.conf"
        if not target.exists():
            logger.error("DataPlane basedir error; %s does not exist", target)
            raise ValueError(f"{target} does not exist")
        self.basedir: pathlib.Path = basedir
        self.base_table_num: int = base_table_num

    @cached_property
    def mux2id(self) -> dict[Mux, int]:
        return build_mux2id(self.basedir / "configs/openvpn")

    @overload
    def get_openvpn_gateway(
        self, mux: Mux, version: Literal[4], peerid: int = 0
    ) -> IPv4Address: ...

    @overload
    def get_openvpn_gateway(
        self, mux: Mux, version: Literal[6], peerid: int = 0
    ) -> IPv6Address: ...

    def get_openvpn_gateway(self, mux: Mux, version: Literal[4, 6], peerid: int = 0) -> IPAddress:
        if version == 4:
            return self.get_openvpn_gateway_v4(mux, peerid)
        if version == 6:
            return self.get_openvpn_gateway_v6(mux, peerid)
        assert_never(version)

    def get_openvpn_gateway_v4(self, mux: Mux, peerid: int = 0) -> IPv4Address:
        muxid = self.mux2id[mux]
        if peerid == 0:
            return IPv4Address(f"100.{64 + muxid}.128.1")
        return IPv4Address(f"100.{64 + muxid}.{peerid // 256}.{peerid % 256}")

    def get_openvpn_gateway_v6(self, mux: Mux, peerid: int = 0) -> IPv6Address:
        muxid = self.mux2id[mux]
        if peerid == 0:
            return IPv6Address(f"2804:269c:ff00:{muxid:x}:1::1")
        return IPv6Address(f"2804:269c:ff00:{muxid:x}::{peerid:x}")

    def update_egresses(
        self,
        prefix2update: Mapping[IPNetwork, Update],
        egress_priority: Sequence[Mux] = (),
    ) -> dict[IPNetwork, Mux]:
        prefixes = set(prefix2update)
        self.unset_egresses(prefixes)
        pfx2mux: dict[IPNetwork, Mux] = {}

        ipr = IPRoute()
        for pfx, upd in prefix2update.items():
            if not upd.announce:
                continue

            egress_mux = upd.find_egress_mux(egress_priority)
            gw = self.get_openvpn_gateway(egress_mux, pfx.version)
            family = socket.AF_INET6 if pfx.version == 6 else socket.AF_INET

            tid = self.get_egress_table(pfx)
            logger.info("pyroute2: rule add from %s lookup %d", pfx, tid)
            ipr.rule("add", priority=tid, table=tid, src=str(pfx), family=family)
            logger.info("pyroute2: route add default via %s table %d", gw, tid)
            ipr.route("add", dst="default", gateway=str(gw), table=tid, family=family)

            pfx2mux[pfx] = egress_mux

        ipr.close()
        return pfx2mux

    def unset_egresses(self, prefixes: Iterable[IPNetwork]) -> None:
        ipr = IPRoute()
        for pfx in set(prefixes):
            tid = self.get_egress_table(pfx)
            logger.info("pyroute2: flush route table %d", tid)
            ipr.flush_routes(table=tid)
            logger.info("pyroute2: rule del prio %d", tid)
            ipr.flush_rules(priority=tid)
        ipr.close()

    def get_egress_table(self, prefix: IPNetwork) -> int:
        """Computes the IP routing table number and rule priority for a source prefix."""
        return self.base_table_num + prefix2id(prefix)

    @staticmethod
    def _ifindex(ipr: IPRoute, ifname: str) -> int:
        idxs = list(ipr.link_lookup(ifname=ifname))
        if not idxs:
            raise RuntimeError(f"Interface {ifname} not found")
        return idxs[0]

    @staticmethod
    def _set_ip(command: Literal["add", "del"], ip: IPInterface, ifname: str) -> None:
        family = socket.AF_INET if ip.version == 4 else socket.AF_INET6
        with IPRoute() as ipr:
            ifindex = DataPlane._ifindex(ipr, ifname)
            logger.info("pyroute2: addr %s %s dev %s", command, ip, ifname)
            ipr.addr(
                command,
                index=ifindex,
                address=str(ip),
                prefixlen=ip.network.prefixlen,
                family=family,
            )

    @staticmethod
    def assign_ip(ip: IPInterface, ifname: str = "lo") -> None:
        """Assigns the given IP address to the interface if not already assigned."""
        if not DataPlane.is_assigned(ip, ifname):
            DataPlane._set_ip("add", ip, ifname)

    @staticmethod
    def unassign_ip(ip: IPInterface, ifname: str = "lo") -> None:
        """Removes the given IP address from the interface if present."""
        if DataPlane.is_assigned(ip, ifname):
            DataPlane._set_ip("del", ip, ifname)

    @staticmethod
    def is_assigned(ip: IPInterface, ifname: str = "lo") -> bool:
        """Checks if the given IP interface is assigned to the interface."""
        family = socket.AF_INET if ip.version == 4 else socket.AF_INET6
        with IPRoute() as ipr:
            ifindex = DataPlane._ifindex(ipr, ifname)
            return any(
                attr[0] in ("IFA_ADDRESS", "IFA_LOCAL") and attr[1] == str(ip.ip)
                for addr in ipr.get_addr(index=ifindex, family=family)
                if addr.get("prefixlen") == ip.network.prefixlen
                for attr in addr.get("attrs", [])
            )

    @staticmethod
    def is_connected(gateway: IPAddress) -> bool:
        """Checks whether one interface is on the same subnet as gateway."""
        family = socket.AF_INET if gateway.version == 4 else socket.AF_INET6
        with IPRoute() as ipr:
            for addr in ipr.get_addr(family=family):
                prefixlen = addr["prefixlen"]
                for attr in addr.get("attrs", []):
                    if attr[0] in ("IFA_ADDRESS", "IFA_LOCAL"):
                        address = attr[1]
                        net = ipaddress.ip_network(f"{address}/{prefixlen}", strict=False)
                        if gateway in net:
                            return True
            return False


def write_egresses(outdir: pathlib.Path, pfx2mux: Mapping[IPNetwork, Mux]) -> None:
    """Save the egress chosen for each prefix to <outdir>/egresses.json."""
    egresses = {str(pfx): str(mux) for pfx, mux in pfx2mux.items()}
    outfd = outdir / "egresses.json"
    outfd.write_text(json.dumps(egresses, indent=2), encoding="utf8")


def prefix2id(prefix: IPNetwork) -> int:
    """Computes an identifier for a prefix based on one of its octets.

    For IPv4, it is based off the value of the 3rd octet of the network address.
    For IPv6, it is based off the value of the 6th octet (bits 40-47 of the prefix).
    """
    if isinstance(prefix, IPv4Network):
        return int(prefix.network_address.packed[2])
    if isinstance(prefix, IPv6Network):  # pyright: ignore[reportUnnecessaryIsInstance]
        return int(prefix.network_address.packed[5])
    assert_never(prefix)


def prefix2string(prefix: IPNetwork) -> str:
    """Convert an IP prefix to a filesystem-safe string."""
    return str(prefix).replace(".", "i").replace(":", "j").replace("/", "s")


class ControlPlane:
    """Announces and withdraws prefixes through the client's BIRD daemons."""

    class Config(BaseModel):
        prefixes: list[IPNetwork]
        v2cfgdir: dict[int, pathlib.Path]
        """BIRD configuration directory per IP version (keys 4 and 6)"""
        v2sock: dict[int, pathlib.Path]
        """BIRD control socket per IP version (keys 4 and 6)"""
        openvpn_cfg_dir: pathlib.Path

        @field_validator("v2cfgdir", "v2sock")
        @classmethod
        def _check_versions(cls, v: dict[int, pathlib.Path]) -> dict[int, pathlib.Path]:
            if set(v) != {4, 6}:
                raise ValueError(f"needs exactly the keys 4 and 6, got {sorted(v)}")
            return v

        @classmethod
        def from_basedir(
            cls,
            path: pathlib.Path,
            prefixes: list[IPNetwork],
        ) -> Self:
            return cls(
                prefixes=prefixes,
                v2cfgdir={4: path / "configs/bird", 6: path / "configs/bird6"},
                v2sock={4: path / "var/bird.ctl", 6: path / "var/bird6.ctl"},
                openvpn_cfg_dir=path / "configs/openvpn",
            )

    class PeeringCommunities:
        @staticmethod
        def do_not_announce(peer_id: int) -> tuple[int, int]:
            return (47065, 1000 + peer_id)

        @staticmethod
        def announce_to(peer_id: int) -> tuple[int, int]:
            return (47065, peer_id)

    class Vultr:
        @staticmethod
        def communities_do_not_announce(upstreams: list[int]) -> list[tuple[int, int]]:
            return [(64600, asn) for asn in upstreams]

        @staticmethod
        def communities_prepend_thrice(upstreams: list[int]) -> list[tuple[int, int]]:
            return [(64603, asn) for asn in upstreams]

        @staticmethod
        def communities_announce_to_upstreams(
            upstreams: list[int],
        ) -> list[tuple[int, int]]:
            return [(20473, 6000)] + [(64699, asn) for asn in upstreams]

    def __init__(self, config: ControlPlane.Config) -> None:
        for cfgdir in config.v2cfgdir.values():
            assert cfgdir.exists(), str(cfgdir)
        assert any(sock.exists() for sock in config.v2sock.values())
        self.config: ControlPlane.Config = config
        self.last_updates: dict[IPNetwork, Update] | None = None
        self._create_routes()

    def deploy(
        self,
        prefix2update: dict[IPNetwork, Update],
    ) -> None:
        """Apply the updates and reload the BIRD daemons involved.

        Raises:
            ValueError: A prefix is not in config.prefixes (BIRD has no route
                for it, so it could not be announced). Nothing is changed.
            RuntimeError: BIRD is not running or rejected the new configuration
                for at least one IP version; the other versions were still
                reloaded.
        """
        known = set(self.config.prefixes)
        unknown = [str(p) for p in prefix2update if p not in known]
        if unknown:
            raise ValueError(f"prefixes not in ControlPlane.Config.prefixes: {unknown}")

        self.last_updates = prefix2update
        for prefix, update in prefix2update.items():
            for mux in update.withdraw:
                self._withdraw_prefix(prefix, mux)
            for announcement in update.announce:
                self._announce(prefix, announcement)
        self._reload_config({p.version for p in prefix2update})

    def withdraw(
        self,
        prefix: IPNetwork | None = None,
        mux: Mux | Literal["all"] | None = None,
    ) -> None:
        if prefix is not None:
            prefixes = [prefix]
        elif self.last_updates:
            prefixes = list(self.last_updates)
        else:
            logger.warning("withdraw call with no prefixes and no prior announcement")
            return

        for pfx in prefixes:
            self._withdraw_prefix(pfx, mux)
        self._reload_config({p.version for p in prefixes})

    def bgp_established(self, mux: Mux, version: Literal[4, 6]) -> bool:
        """Whether the mux's BGP session is established.

        Returns False if that version's BIRD is not running.

        Raises:
            RuntimeError: birdc failed (e.g., BIRD has no protocol for the mux).
        """
        sock = self.config.v2sock[version]
        if not sock.is_socket():
            return False
        proc = subprocess.run(
            ["birdc", "-s", str(sock), "show", "protocols", str(mux)],
            check=False,
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            logger.warning(
                "birdc show protocols %s on %s exited with status %d", mux, sock, proc.returncode
            )
            logger.warning("%s", proc.stdout)
            logger.warning("%s", proc.stderr)
            msg = (proc.stdout + proc.stderr).strip()
            raise RuntimeError(f"birdc show protocols {mux} on {sock} failed: {msg}")
        # Summary line: Name Proto Table State Since Info. BIRD shows Info
        # "Established" only while the protocol is up. The trailing space in
        # the prefix keeps vtrmiami from matching a longer name like vtrmiamitest.
        name = str(mux)
        return any(
            line.startswith(f"{name} ") and line.rstrip().endswith("Established")
            for line in proc.stdout.splitlines()
        )

    def _withdraw_prefix(self, prefix: IPNetwork, mux: Mux | Literal["all"] | None) -> None:
        if mux is None or mux == "all":
            for emux in Mux:
                self._config_file(prefix, emux).unlink(missing_ok=True)
            return

        self._config_file(prefix, mux).unlink(missing_ok=True)

    def _announce(self, prefix: IPNetwork, ann: Announcement) -> None:
        for mux in ann.muxes:
            config_file = self._config_file(prefix, mux)
            data = ControlPlane._render_bird_config(prefix, ann)
            config_file.write_text(data, encoding="utf8")

    @staticmethod
    def _prefix_fn(prefix: IPNetwork) -> str:
        """File-name form of a prefix, as `peering prefix` writes it."""
        return str(prefix).replace("/", "-").replace(":", "i")

    def _config_file(self, prefix: IPNetwork, mux: Mux) -> pathlib.Path:
        fn = f"export_{mux}_{self._prefix_fn(prefix)}.conf"
        return self.config.v2cfgdir[prefix.version] / "prefix-filters" / fn

    def _create_routes(self) -> None:
        for version in (4, 6):
            (self.config.v2cfgdir[version] / "prefix-filters").mkdir(parents=True, exist_ok=True)
            (self.config.v2cfgdir[version] / "route-announcements").mkdir(
                parents=True, exist_ok=True
            )
        for pfx in self.config.prefixes:
            fpath = self.config.v2cfgdir[pfx.version] / "route-announcements" / self._prefix_fn(pfx)
            fpath.write_text(f"route {pfx} unreachable;\n", encoding="utf8")

    def _reload_config(self, versions: Iterable[int] = (4, 6)) -> None:
        """Reload the BIRD daemons for `versions`.

        Every version is reloaded even if another one fails, so a withdrawal
        reaches every running BIRD. Raises one RuntimeError listing every
        version whose BIRD is down or rejected the configuration.
        """
        failures: list[str] = []
        for version in sorted(set(versions)):
            sock = self.config.v2sock[version]
            if not sock.is_socket():
                logger.warning(
                    "%s is not a unix socket, BIRD for IPv%d is not running", sock, version
                )
                failures.append(f"BIRD for IPv{version} is not running ({sock} is not a socket)")
                continue
            proc = subprocess.run(
                ["birdc", "-s", str(sock), "configure"],
                check=False,
                capture_output=True,
                text=True,
            )
            if proc.returncode != 0:
                logger.warning(
                    "birdc reconfigure of %s exited with status %d", sock, proc.returncode
                )
                logger.warning("%s", proc.stdout)
                logger.warning("%s", proc.stderr)
                msg = (proc.stdout + proc.stderr).strip()
                failures.append(f"reconfiguring BIRD for IPv{version} ({sock}) failed: {msg}")
        if failures:
            raise RuntimeError("; ".join(failures))

    @staticmethod
    def _render_bird_config(prefix: IPNetwork, ann: Announcement) -> str:
        lines = [f"if ( net = {prefix} ) then {{"]
        for asn in reversed(ann.prepend):
            lines.append(f"    bgp_path.prepend({asn});")
        for c in ann.peer_ids:
            lines.append(f"    bgp_community.add((47065,{c}));")
        for c1, c2 in ann.communities:
            lines.append(f"    bgp_community.add(({c1},{c2}));")
        for c1, c2, c3 in ann.large_communities:
            lines.append(f"    bgp_large_community.add(({c1},{c2},{c3}));")
        lines.append("    accept;")
        lines.append("}")
        return "\n".join(lines) + "\n"


class Sequencer:
    """Runs rounds of BGP updates, calling measurement callbacks in each round.

    A round deploys one update per prefix, waits `convergence_wait`, runs the
    callbacks, then waits until the round has lasted at least `round_duration`
    seconds since the deploy. Prefixes are withdrawn before the first round and
    whenever run() exits. An exception in a round stops the run and propagates
    to the caller after the withdraw. Callbacks set up their own data plane.
    """

    class Config(BaseModel):
        description: str
        basedir: pathlib.Path
        outdir: pathlib.Path
        prefixes: list[IPNetwork]
        round_duration: int
        """Minimum round duration in seconds, from deploy (MIN_ROUND_WAIT also applies)"""
        withdraw_every_round: bool
        withdraw_duration: int
        updates: list[Update]
        convergence_wait: int = Field(15 * 60, ge=0)
        """Seconds between deploying a round and running its callbacks"""

    class RoundCallback[CallbackData](BaseModel):
        name: str
        func: Callable[
            [
                dict[IPNetwork, Update],  # prefix2update
                pathlib.Path,  # round_outdir
                CallbackData,
            ],
            dict[str, float],  # event label-to-timestamp mapping
        ]
        data: CallbackData

    def __init__(self, config: Sequencer.Config) -> None:
        self.config: Sequencer.Config = config
        self.control_plane: ControlPlane = ControlPlane(
            ControlPlane.Config.from_basedir(config.basedir, config.prefixes)
        )
        logger.info(
            "Sequencer using %d prefixes to issue %d updates",
            len(self.config.prefixes),
            len(self.config.updates),
        )

    def run(self, callbacks: list[RoundCallback[Any]], first_round: int = 0) -> None:
        roundidx = first_round
        updates_iter = itertools.islice(
            self.config.updates, first_round * len(self.config.prefixes), None
        )

        try:
            # Inside the try: a failed or interrupted initial withdrawal is
            # retried by the cleanup below.
            self._withdraw_all()
            logger.info(
                "Waiting %ds for initial withdrawals to converge", self.config.withdraw_duration
            )
            time.sleep(self.config.withdraw_duration)
            while True:
                tstamps: dict[str, float] = {}
                pfx2upd = self._collect_updates(updates_iter)
                if not pfx2upd:
                    break

                try:
                    self._run_round(roundidx, pfx2upd, callbacks, tstamps)
                except BaseException:
                    logger.error("Round %d failed; withdrawing and stopping", roundidx)
                    raise

                roundidx += 1
        finally:
            # On any exit, including an error or KeyboardInterrupt in a round:
            # never leave prefixes announced. Errors propagate to the caller.
            self._withdraw_all()

    def _withdraw_all(self) -> None:
        """Withdraw every configured prefix from every mux (one reload per IP version)."""
        logger.info("Withdrawing %d prefixes from all muxes", len(self.config.prefixes))
        self.control_plane.deploy({pfx: Update(withdraw=set(Mux)) for pfx in self.config.prefixes})

    def _run_round(
        self,
        roundidx: int,
        pfx2upd: dict[IPNetwork, Update],
        callbacks: list[RoundCallback[Any]],
        tstamps: dict[str, float],
    ) -> None:
        logger.info("#####################################################")
        logger.info("Starting round %d", roundidx)
        tstamps["round-start"] = time.time()

        round_outdir = self.config.outdir / f"round{roundidx}"
        round_outdir.mkdir(parents=True, exist_ok=True)

        try:
            self._save_round_artifacts(round_outdir, pfx2upd)

            tstamps["deploy-pfx2ann"] = time.time()
            self.control_plane.deploy(pfx2upd)

            tstamps["convergence-start"] = time.time()
            logger.info("Waiting %ds for BGP convergence", self.config.convergence_wait)
            time.sleep(self.config.convergence_wait)
            tstamps["convergence-end"] = time.time()

            self._run_callbacks(callbacks, pfx2upd, round_outdir, tstamps)
            self._wait_for_round_duration(tstamps)

            if self.config.withdraw_every_round:
                self._withdraw_after_round(roundidx, tstamps)
        finally:
            outfd = round_outdir / "timestamps.json"
            outfd.write_text(json.dumps(tstamps, indent=2), encoding="utf8")

    def _collect_updates(self, updates_iter: Iterator[Update]) -> dict[IPNetwork, Update]:
        pfx2upd: dict[IPNetwork, Update] = {}
        for prefix in self.config.prefixes:
            try:
                pfx2upd[prefix] = next(updates_iter)
            except StopIteration:
                break
        return pfx2upd

    def _save_round_artifacts(
        self,
        round_outdir: pathlib.Path,
        pfx2upd: dict[IPNetwork, Update],
    ) -> None:
        logger.debug("Saving announcements.json for %s", round_outdir)
        announcements = {str(pfx): upd.model_dump(mode="json") for pfx, upd in pfx2upd.items()}
        outfd = round_outdir / "announcements.json"
        outfd.write_text(json.dumps(announcements, indent=2), encoding="utf8")

    def _run_callbacks(
        self,
        callbacks: list[RoundCallback[Any]],
        pfx2upd: dict[IPNetwork, Update],
        round_outdir: pathlib.Path,
        tstamps: dict[str, float],
    ) -> None:
        logger.info("Running callbacks for %s", round_outdir)
        tstamps["callbacks-start"] = time.time()
        for cb in callbacks:
            tstamps[f"cb-{cb.name}-start"] = time.time()
            cb_tstamps = cb.func(pfx2upd, round_outdir, cb.data)
            tstamps[f"cb-{cb.name}-end"] = time.time()
            duration = tstamps[f"cb-{cb.name}-end"] - tstamps[f"cb-{cb.name}-start"]
            logger.info("    %s completed in %fs", cb.name, duration)
            cb_tstamps = {f"cb-{cb.name}/{k}": v for k, v in cb_tstamps.items()}
            tstamps.update(cb_tstamps)
        tstamps["callbacks-end"] = time.time()

    def _wait_for_round_duration(self, tstamps: dict[str, float]) -> None:
        """Sleep until at least MIN_ROUND_WAIT since deploy."""
        min_duration = max(self.config.round_duration, MIN_ROUND_WAIT)
        elapsed = time.time() - tstamps["deploy-pfx2ann"]
        round_wait = max(0.0, min_duration - elapsed)
        logger.info(
            "Round at %.0fs of its minimum %ds; sleeping %.0fs", elapsed, min_duration, round_wait
        )
        time.sleep(round_wait)
        tstamps["round-end"] = time.time()

    def _withdraw_after_round(self, roundidx: int, tstamps: dict[str, float]) -> None:
        logger.info("Starting withdraw after round %d", roundidx)
        tstamps["withdraw-start"] = time.time()
        self.control_plane.withdraw()
        logger.info("Waiting %ds for withdrawals to converge", self.config.withdraw_duration)
        time.sleep(self.config.withdraw_duration)
        tstamps["withdraw-end"] = time.time()


@lru_cache(maxsize=3)
def build_mux2id(cfgs_dir: pathlib.Path) -> dict[Mux, int]:
    """Builds the mux to ID mapping by reading OpenVPN configuration files.

    Raises:
        RuntimeError: When OpenVPN configurations are not found.
    """
    if not (cfgs_dir / "amsterdam01.conf").exists():
        cfgs_dir = cfgs_dir / "configs/openvpn"
        if not (cfgs_dir / "amsterdam01.conf").exists():
            raise RuntimeError("OpenVPN configurations not found")

    mux2id: dict[Mux, int] = {}
    dev_re = re.compile(r"^dev\s+tap(\d+)", re.MULTILINE)

    for fn in sorted(cfgs_dir.glob("*.conf")):
        try:
            mux = Mux(fn.stem)
        except ValueError:
            logger.warning("OpenVPN config %s does not match a known MuxName", fn)
            continue
        content = fn.read_text()
        match = dev_re.search(content)
        if match:
            mux2id[mux] = int(match.group(1))

    assert mux2id
    return mux2id



IXP_TRANSIT_PROVIDERS_V4: dict[Mux, dict[int, list[int]]] = {
    Mux.amsterdam01: {
        # PeerASN: list[sessionIDs]
        12859: [60, 61],  # Bit
        8283: [641],  # Coloclue
        # 8283: [52, 641],  # Coloclue
    },
    Mux.saopaulo01: {
        263444: [637],  # OpenX
    },
    Mux.seattle01: {
        3130: [592],  # RGNet
    },
}

IXP_ROUTE_SERVERS_V4: dict[Mux, dict[int, list[int]]] = {
    Mux.amsterdam01: {
        6777: [27, 29],  # Route Servers
    },
    Mux.saopaulo01: {
        26162: [606, 607],  # Route Servers
    },
    Mux.seattle01: {
        33108: [1, 2],  # Route Servers
    },
}

IXP_SPECIAL_PEERS_V4: dict[Mux, dict[int, list[int]]] = {
    Mux.amsterdam01: {
        6777: [27, 29],  # Route Servers
        12859: [60, 61],  # Bit
        8283: [641],  # Coloclue
        # 8283: [52, 641],  # Coloclue
        6939: [32],  # Hurricane Electric
    },
    Mux.saopaulo01: {
        26162: [606, 607],  # Route Servers
        263444: [637],  # OpenX
        6939: [469],  # Hurricane Electric
    },
    Mux.seattle01: {
        33108: [1, 2],  # Route Servers
        3130: [592],  # RGNet
        6939: [159],  # Hurricane Electric
    },
}

IXP_TRANSIT_PROVIDERS_V6: dict[Mux, dict[int, list[int]]] = {
    # HE (in IXP_SPECIAL_PEERS_V6) sends a near-complete IPv6 table but does
    # not propagate our announcements, so it is a peer, not a provider.
    Mux.amsterdam01: {
        12859: [95, 96],  # Bit
        8283: [642],  # Coloclue
        # 8283: [94, 642],  # Coloclue
    },
    Mux.saopaulo01: {
        263444: [638],  # OpenX
    },
    Mux.seattle01: {
        3130: [593],  # RGNet
    },
}

IXP_ROUTE_SERVERS_V6: dict[Mux, dict[int, list[int]]] = {
    Mux.amsterdam01: {
        6777: [71, 72],  # Route Servers
    },
    Mux.saopaulo01: {
        26162: [461, 463],  # Route Servers
    },
    Mux.seattle01: {
        33108: [5, 6],  # Route Servers
    },
}

IXP_SPECIAL_PEERS_V6: dict[Mux, dict[int, list[int]]] = {
    Mux.amsterdam01: {
        6777: [71, 72],  # Route Servers
        12859: [95, 96],  # Bit
        8283: [642],  # Coloclue
        # 8283: [94, 642],  # Coloclue
        6939: [73],  # Hurricane Electric
    },
    Mux.saopaulo01: {
        26162: [461, 463],  # Route Servers
        263444: [638],  # OpenX
        6939: [468],  # Hurricane Electric
    },
    Mux.seattle01: {
        33108: [5, 6],  # Route Servers
        3130: [593],  # RGNet
        6939: [160],  # Hurricane Electric
    },
}

MUX_SETS: dict[str, list[Mux]] = {
    "europe": [
        Mux.vtramsterdam,
        Mux.vtrfrankfurt,
        Mux.vtrlondon,
        Mux.vtrmadrid,
        Mux.vtrmanchester,
        Mux.vtrparis,
        Mux.vtrstockholm,
        Mux.vtrwarsaw,
    ],
    "na": [
        Mux.vtratlanta,
        Mux.vtrchicago,
        Mux.vtrdallas,
        Mux.vtrlosangelas,
        Mux.vtrmiami,
        Mux.vtrnewjersey,
        Mux.vtrseattle,
        Mux.vtrsilicon,
        Mux.vtrtoronto,
    ],
    "sa": [
        Mux.vtrsantiago,
        Mux.vtrsaopaulo,
    ],
    "asia": [
        Mux.vtrbangalore,
        Mux.vtrdelhi,
        Mux.vtrmelbourne,
        Mux.vtrmumbai,
        Mux.vtrosaka,
        Mux.vtrseoul,
        Mux.vtrsingapore,
        Mux.vtrsydney,
        Mux.vtrtokyo,
    ],
    "japan": [
        Mux.vtrosaka,
        Mux.vtrtokyo,
    ],
    "india": [
        Mux.vtrbangalore,
        Mux.vtrdelhi,
        Mux.vtrmumbai,
    ],
}


PROTOCOL_REGEX = re.compile(r"up(?P<peerid>\d+)_(?P<asn>\d+)")


def protocol_to_peerid_asn(proto: str) -> tuple[int, int]:
    m = PROTOCOL_REGEX.match(proto)
    if not m:
        raise ValueError(f"Invalid protocol name {proto}")
    peerid = int(m.group("peerid"))
    asn = int(m.group("asn"))
    return (peerid, asn)
