import pytest

from airlock.control.tickets import TicketStore


class Clock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def store(tmp_path, clock) -> TicketStore:
    return TicketStore(tmp_path / "airlock.db", lease_seconds=60, max_attempts=3, clock=clock)
