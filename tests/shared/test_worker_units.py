"""The daemons that a worker starts carry the traffic of customers: a restart of the worker, or an upgrade of its package, leaves them alone.
systemd kills everything in the unit when it stops, unless the unit says otherwise."""
import configparser
from pathlib import Path

import pytest

UNITS = Path(__file__).resolve().parents[2] / "etc/systemd"


@pytest.mark.parametrize("worker, daemon", [("lb", "haproxy and keepalived"), ("vpn", "charon"), ("bgp", "bird"), ("file-store", "ganesha and smbd"),
                                            ("container", "the containers")])
def test_the_daemons_of_a_worker_outlive_it(worker, daemon):
    unit = configparser.ConfigParser(strict=False, interpolation=None)
    unit.optionxform = str
    unit.read(UNITS / f"cloudx-{worker}-worker.service")
    assert unit["Service"].get("KillMode") == "process", f"{daemon} would stop with cloudx-{worker}-worker"
