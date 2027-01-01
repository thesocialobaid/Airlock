"""The network check, against what Docker reports for a safe private network."""

import copy

import pytest

from airlock.control.egress import ISOLATED, Egress, network_violations

SAFE = {
    "Internal": True,
    "EnableIPv6": False,
    "Options": {ISOLATED: "isolated"},
    "Containers": {"1": {"Name": "proxy"}, "2": {"Name": "sandbox"}},
}
MEMBERS = {"proxy", "sandbox"}


def test_a_private_network_passes():
    assert network_violations(SAFE, MEMBERS) == []
    assert network_violations(SAFE | {"Containers": {}}, MEMBERS) == []


@pytest.mark.parametrize(
    "change",
    [
        {"Internal": False},
        {"EnableIPv6": True},
        {"Options": {}},
        {"Options": {ISOLATED: "nat"}},
        {"Containers": {"1": {"Name": "proxy"}, "3": {"Name": "stranger"}}},
    ],
)
def test_each_opening_is_refused(change):
    assert len(network_violations(copy.deepcopy(SAFE) | change, MEMBERS)) == 1


def test_a_setting_missing_from_the_report_is_refused():
    assert len(network_violations({}, MEMBERS)) == 3


def test_the_key_never_appears_in_logs():
    assert "secret" not in repr(Egress(api_key="secret", models=("m",), token_limit=1))
