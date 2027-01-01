"""The pre-launch check, against the settings Docker reports for a safe container."""

import copy

import pytest

from airlock.contracts.sandbox import Job
from airlock.control.sandbox import GVISOR, violations

SAFE = {
    "HostConfig": {
        "Runtime": "runsc", "NetworkMode": "none", "ReadonlyRootfs": True, "Privileged": False,
        "CapAdd": None, "CapDrop": ["ALL"], "SecurityOpt": ["no-new-privileges"],
        "Memory": 67108864, "MemorySwap": 67108864, "NanoCpus": 1000000000, "PidsLimit": 32,
        "Devices": [], "DeviceRequests": None, "PidMode": "", "IpcMode": "private",
        "UTSMode": "", "UsernsMode": "", "RestartPolicy": {"Name": "no"},
        "PortBindings": {}, "PublishAllPorts": False,
        "Tmpfs": {"/tmp": "rw,size=16m", "/workspace": "rw,size=16m"},  # noqa: S108
    },
    "Mounts": [],
    "NetworkSettings": {"Networks": {"none": {}}},
    "Config": {
        "User": "1000:1000",
        "Labels": {"airlock.instance": "main", "airlock.run_id": "1-1"},
    },
}


def test_a_locked_down_container_passes():
    assert violations(SAFE, GVISOR) == []


@pytest.mark.parametrize(
    ("section", "setting", "unsafe"),
    [
        ("HostConfig", "Runtime", "runc"),
        ("HostConfig", "NetworkMode", "bridge"),
        ("NetworkSettings", "Networks", {"none": {}, "bridge": {}}),
        ("HostConfig", "PortBindings", {"80/tcp": [{"HostPort": "80"}]}),
        ("HostConfig", "PublishAllPorts", True),
        ("HostConfig", "ReadonlyRootfs", False),
        ("HostConfig", "Privileged", True),
        ("HostConfig", "CapAdd", ["SYS_ADMIN"]),
        ("HostConfig", "CapDrop", None),
        ("HostConfig", "SecurityOpt", None),
        ("HostConfig", "SecurityOpt", ["no-new-privileges", "seccomp=unconfined"]),
        ("HostConfig", "MemorySwap", -1),
        ("HostConfig", "NanoCpus", 0),
        ("HostConfig", "PidsLimit", None),
        ("HostConfig", "PidsLimit", -1),
        ("HostConfig", "Devices", [{"PathOnHost": "/dev/kmsg"}]),
        ("HostConfig", "DeviceRequests", [{"Driver": "nvidia"}]),
        ("HostConfig", "PidMode", "host"),
        ("HostConfig", "IpcMode", "host"),
        ("HostConfig", "UTSMode", "host"),
        ("HostConfig", "UsernsMode", "host"),
        ("HostConfig", "RestartPolicy", {"Name": "always"}),
        ("HostConfig", "Tmpfs", {"/workspace": "rw"}),
        (None, "Mounts", [{"Source": "/var/run/docker.sock"}]),
        ("Config", "User", ""),
        ("Config", "User", "0:0"),
        ("Config", "User", "root"),
        ("Config", "Labels", {"airlock.instance": "main"}),
    ],
)
def test_each_unsafe_setting_is_refused(section, setting, unsafe):
    container = copy.deepcopy(SAFE)
    (container[section] if section else container)[setting] = unsafe
    assert len(violations(container, GVISOR)) == 1


def test_a_container_without_a_memory_limit_is_refused():
    container = copy.deepcopy(SAFE)
    container["HostConfig"] |= {"Memory": 0, "MemorySwap": 0}  # Docker's defaults
    assert violations(container, GVISOR) == ["must limit memory"]


def test_a_setting_missing_from_the_report_is_refused():
    container = copy.deepcopy(SAFE)
    del container["HostConfig"]["NetworkMode"]
    assert len(violations(container, GVISOR)) == 1


def test_a_job_needs_a_command():
    with pytest.raises(ValueError, match="command"):
        Job(image="busybox", command=(), files=b"")
