from __future__ import annotations

import argparse
import ipaddress
import logging
import pathlib
import subprocess
import time
from pathlib import Path

from pydantic import BaseModel, Field, model_validator

from peering import (
    Announcement,
    DataPlane,
    IPAddress,
    IPNetwork,
    Mux,
    Update,
    prefix2string,
    write_egresses,
)

REPO_ROOT = pathlib.Path(__file__).resolve().parents[4]
logger = logging.getLogger(__name__)


class MeasureCatchmentsCallbackData(BaseModel):
    basedir: pathlib.Path
    """Location of PEERING installation on disk"""
    targets_fn: pathlib.Path
    """File with one target IP address per line"""
    egress_priority: list[Mux] = Field(default_factory=list[Mux])
    """Muxes preferred as egress (see Update.find_egress_mux)"""
    pkts_per_sec: int = Field(800, lt=4000, gt=0)
    """Probing rate (one prefix at a time)"""

    @model_validator(mode="after")
    def check_replies_le_probes(self):
        if not (fp := self.basedir / "configs/openvpn/amsterdam01.conf").exists():
            raise ValueError(f"PEERING install basedir mismatch: {fp} does not exist")
        if not (fp := self.basedir / "utils/measure-catchments").exists():
            raise ValueError(f"utils/measure-catchments not found: {fp} does not exist")
        if not self.targets_fn.exists():
            raise ValueError(f"Targets file {self.targets_fn} does not exist")
        return self


def round_callback(
    pfx2upd: dict[IPNetwork, Update],
    outputdir: pathlib.Path,
    data: MeasureCatchmentsCallbackData,
) -> dict[str, float]:
    """Sequencer callback: route each prefix's traffic out its egress mux, then measure."""
    dataplane = DataPlane(data.basedir)
    pfx2egress = dataplane.update_egresses(pfx2upd, data.egress_priority)
    try:
        write_egresses(outputdir, pfx2egress)
        return _measure(pfx2egress, pfx2upd, outputdir, data)
    finally:
        dataplane.unset_egresses(pfx2upd)


def _measure(
    pfx2egress: dict[IPNetwork, Mux],
    pfx2upd: dict[IPNetwork, Update],
    outputdir: pathlib.Path,
    data: MeasureCatchmentsCallbackData,
) -> dict[str, float]:
    """Executes catchment measurements for each announced prefix"""
    tstamps: dict[str, float] = {}
    dataplane = DataPlane(data.basedir)
    for pfx in pfx2upd:
        mux = pfx2egress.get(pfx)
        if mux is None:
            logger.error("No egress mux selected for %s", pfx)
            continue
        source = ipaddress.ip_interface(next(pfx.hosts()))
        gateway = dataplane.get_openvpn_gateway(mux, pfx.version)
        DataPlane.assign_ip(source)
        if not DataPlane.is_connected(gateway):
            logger.error("Gateway %s is not reachable on any directly-connected subnet", gateway)
            continue
        icmp_id = dataplane.get_egress_table(pfx)
        config = PingerConfig(
            tool_dir=data.basedir / "utils" / "measure-catchments",
            source=source.ip,
            targets_fn=data.targets_fn,
            output_dir=outputdir / f"catchment-{prefix2string(pfx)}",
            icmp_id=icmp_id,
            pkts_per_sec=data.pkts_per_sec,
        )
        logger.info("Launching catchment measurements for %s", pfx)
        new_ts = launch_prefix_measurement(config)
        tstamps.update({f"catchments-{prefix2string(pfx)}/{k}": v for k, v in new_ts.items()})
    return tstamps


class PingerConfig(BaseModel):
    tool_dir: pathlib.Path
    source: IPAddress
    targets_fn: pathlib.Path
    output_dir: pathlib.Path
    icmp_id: int
    pkts_per_sec: int = Field(..., gt=0)


def _run(*params: str | pathlib.Path) -> None:
    """Run a command, logging its output and raising if it fails."""
    cmd = [str(p) for p in params]
    logger.info("running %s", " ".join(cmd))
    try:
        subprocess.run(cmd, capture_output=True, check=True)
    except subprocess.CalledProcessError as cpe:
        logger.error("stdout: %s", cpe.stdout)
        logger.error("stderr: %s", cpe.stderr)
        raise


def launch_prefix_measurement(config: PingerConfig) -> dict[str, float]:
    tool_dir = config.tool_dir
    source = str(config.source)
    tstamps: dict[str, float] = {}
    config.output_dir.mkdir(parents=True, exist_ok=True)

    try:
        tstamps["launch-tcpdump"] = time.time()
        _run(tool_dir / "launch-tcpdump.sh", "-i", source, "-o", config.output_dir, *Mux)
        tstamps["launch-pinger"] = time.time()
        _run(
            tool_dir / "launch-pinger.sh",
            "-i",
            source,
            "-t",
            config.targets_fn,
            "-I",
            str(config.icmp_id),
            "-r",
            str(config.pkts_per_sec),
        )
    except subprocess.CalledProcessError:
        logger.exception("Error measuring catchments")
    finally:
        tstamps["kill-tcpdump"] = time.time()
        _run(tool_dir / "kill-tcpdump.sh", "-f", config.output_dir / "pids.txt")

    return tstamps


def main() -> None:
    parser = argparse.ArgumentParser(description="Measure catchments using ICMP pings")

    parser.add_argument(
        "--prefix",
        dest="prefix",
        type=str,
        required=True,
        metavar="PREFIX",
        help="Source prefix, .1 address will be used as source",
    )
    parser.add_argument(
        "--hitlist",
        dest="targets_fn",
        type=Path,
        required=True,
        metavar="FILE",
        help="File containing one target to probe per line",
    )
    parser.add_argument(
        "--outdir",
        dest="outdir",
        type=Path,
        required=True,
        metavar="DIR",
        help="Directory where to store tcpdump files",
    )
    parser.add_argument(
        "--mux",
        dest="mux",
        type=Mux,
        help="PEERING mux name to use as egress",
        required=True,
        metavar="MUX",
    )
    parser.add_argument(
        "--pps",
        dest="pkts_per_sec",
        type=int,
        help="Packets per second",
        default=200,
    )

    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(name)s %(message)s")
    pfx = ipaddress.ip_network(args.prefix)
    dp = DataPlane(REPO_ROOT)
    gateway = dp.get_openvpn_gateway(args.mux, pfx.version)
    hostlen = 32 if pfx.version == 4 else 128
    source = ipaddress.ip_interface((next(pfx.hosts()), hostlen))
    if not DataPlane.is_connected(gateway):
        raise RuntimeError(f"Gateway {gateway} is not reachable on any directly-connected subnet")

    remove_ip = False
    if not DataPlane.is_assigned(source):
        DataPlane.assign_ip(source)
        remove_ip = True

    dp.update_egresses({pfx: Update(announce=[Announcement(muxes={args.mux})])})
    config = PingerConfig(
        tool_dir=REPO_ROOT / "utils" / "measure-catchments",
        source=source.ip,
        targets_fn=args.targets_fn,
        output_dir=args.outdir,
        icmp_id=dp.get_egress_table(pfx),
        pkts_per_sec=args.pkts_per_sec,
    )
    launch_prefix_measurement(config)
    dp.unset_egresses([pfx])
    if remove_ip:
        DataPlane.unassign_ip(source)


if __name__ == "__main__":
    main()
