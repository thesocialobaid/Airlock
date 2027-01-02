"""Removing what dead runs left behind, without touching live ones."""

import pytest

from airlock.control.reaper import reap


class FakeSandboxes:
    def __init__(self, *run_ids, broken=()):
        self.present = set(run_ids)
        self.broken = broken
        self.on_list = lambda: None

    def run_ids(self):
        found = set(self.present)
        self.on_list()
        return found

    def remove(self, run_id):
        if run_id in self.broken:
            raise OSError(f"cannot remove {run_id}")
        self.present.discard(run_id)


def test_only_dead_runs_are_removed(store, clock):
    store.add(1, "Title", "Body")
    dead = store.claim()
    clock.now += 60
    live = store.claim()
    sandboxes = FakeSandboxes(dead.run_id, live.run_id)
    reap(store, [sandboxes])
    assert sandboxes.present == {live.run_id}


def test_a_run_that_starts_during_the_sweep_survives(store):
    store.add(1, "Title", "Body")
    sandboxes = FakeSandboxes()

    def start_run():
        sandboxes.started = store.claim().run_id
        sandboxes.present.add(sandboxes.started)

    # The run is claimed as the listing happens, and the listing already includes it.
    def run_ids():
        start_run()
        return set(sandboxes.present)

    sandboxes.run_ids = run_ids
    reap(store, [sandboxes])
    assert sandboxes.present == {sandboxes.started}


def test_one_failed_removal_does_not_stop_the_rest(store):
    sandboxes = FakeSandboxes("1-1", "2-1", broken={"1-1"})
    with pytest.raises(ExceptionGroup):
        reap(store, [sandboxes])
    assert sandboxes.present == {"1-1"}
