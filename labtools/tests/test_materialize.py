"""Files passed in the environment by Agent HQ (materialize.py), and the host key scanner's
input checks (hostkeys.py)."""

from __future__ import annotations

import os
import stat

import pytest

from labtools import common
from labtools.hostkeys import known_hosts_name, parse
from labtools.materialize import materialize


def test_env_files_are_written_and_pointed_at(tmp_path, monkeypatch):
    monkeypatch.setenv("LAB_INVENTORY_YAML", "proxmox:\n  url: https://pve.lab:8006\n")
    monkeypatch.setenv("LAB_CA_PEM", "-----BEGIN CERTIFICATE-----\nabc\n-----END CERTIFICATE-----")
    monkeypatch.setenv("LABTOOLS_SSH_KEY_DATA", "-----BEGIN OPENSSH PRIVATE KEY-----\nxyz\n-----END OPENSSH PRIVATE KEY-----\n")
    monkeypatch.setenv("LABTOOLS_SSH_KNOWN_HOSTS_DATA", "")  # empty: nothing written
    for v in ("LABTOOLS_SSH_KNOWN_HOSTS", "LAB_CA_FILE", "LABTOOLS_SSH_KEY"):  # put back afterwards
        monkeypatch.delenv(v, raising=False)
    done = materialize(str(tmp_path / "files"))
    assert done == ["LAB_INVENTORY", "LAB_CA_FILE", "LABTOOLS_SSH_KEY"]
    assert "LAB_INVENTORY_YAML" not in os.environ and "LABTOOLS_SSH_KEY_DATA" not in os.environ
    key = tmp_path / "files" / "id_ed25519"
    assert os.environ["LABTOOLS_SSH_KEY"] == str(key) and stat.S_IMODE(key.stat().st_mode) == 0o600
    assert "LABTOOLS_SSH_KNOWN_HOSTS" not in os.environ
    common.inventory.cache_clear()
    assert common.inventory()["proxmox"]["url"] == "https://pve.lab:8006"
    assert (tmp_path / "files" / "root_ca.crt").read_text().endswith("-----END CERTIFICATE-----\n")


def test_nothing_set_changes_nothing(tmp_path, monkeypatch):
    for v in ("LAB_INVENTORY_YAML", "LAB_CA_PEM", "LABTOOLS_SSH_KEY_DATA", "LABTOOLS_SSH_KNOWN_HOSTS_DATA"):
        monkeypatch.delenv(v, raising=False)
    before = os.environ.get("LAB_INVENTORY")
    assert materialize(str(tmp_path / "files")) == []
    assert os.environ.get("LAB_INVENTORY") == before and not (tmp_path / "files").exists()


@pytest.mark.parametrize("target,want", [
    ("dhcp.home.arpa", ("dhcp.home.arpa", 22)),
    ("dns.home.arpa:2222", ("dns.home.arpa", 2222)),
    ("10.0.0.5", ("10.0.0.5", 22)),
    ("[fd00::5]:2200", ("fd00::5", 2200)),
])
def test_scan_targets(target, want):
    assert parse(target) == want


@pytest.mark.parametrize("target", ["-oProxyCommand=x", "host;rm", "host:0", "host:99999", "a b"])
def test_scan_targets_that_could_be_options_are_refused(target):
    with pytest.raises(ValueError):
        parse(target)


def test_known_hosts_names():
    assert known_hosts_name("dhcp.home.arpa", 22) == "dhcp.home.arpa"
    assert known_hosts_name("dns.home.arpa", 2222) == "[dns.home.arpa]:2222"
