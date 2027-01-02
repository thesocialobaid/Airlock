"""Four mock tickets through the whole control plane, with a scripted Coder and Reviewer.

SQLite and Git are real. GitHub is faked, and the test plays the orchestrator.
"""

from conftest import patch

from airlock.control.publish import publish
from airlock.control.tickets import State, Work

TICKETS = {
    1: ("Add a greeting", ["good"]),
    2: ("Fix the date format", ["rejected", "good"]),
    3: ("Handle empty input", ["crash", "good"]),
    4: ("Rewrite the parser", ["tests fail", "tests fail", "tests fail"]),
}


def test_mock_tickets_reach_the_right_outcome(store, repo, prs, clock):
    for ticket_id, (title, _) in TICKETS.items():
        store.add(ticket_id, title, f"Details of {title}")
    base = repo.remote_head("main")
    trace = {ticket_id: [] for ticket_id in TICKETS}

    while True:
        claim = store.claim()
        if claim is None:
            clock.now += 60  # let any crashed run's lease lapse, then look once more
            claim = store.claim()
            if claim is None:
                break
        steps, (title, script) = trace[claim.ticket_id], TICKETS[claim.ticket_id]
        assert claim.title == title

        if claim.state is State.NEEDS_ESCALATION:
            assert claim.failed_work.patch == patch("attempt 3")
            assert claim.last_failure == "tests fail"
            draft = prs.create(f"airlock/ticket-{claim.ticket_id}", title, claim.last_failure)
            store.escalated(claim, draft)
            steps.append("escalated")
            continue

        outcome = script[claim.attempt - 1]
        diff = patch(f"attempt {claim.attempt}")
        work = Work(base, diff, repo.commit_patch(base, diff, claim.ticket_id))
        steps.append(outcome)
        if outcome == "crash":
            continue
        if outcome == "tests fail":
            store.fail(claim, outcome, work)
            continue
        store.mark_safe(claim, work.commit_sha)
        claim = store.checks_passed(claim, work)
        if outcome == "rejected":
            store.fail(claim, outcome)
            continue
        claim = store.review_passed(claim, work.commit_sha)
        publish(store, repo, prs, claim, title=title, body=claim.body)
        steps.append("delivered")

    for ticket_id, steps in trace.items():
        print(f"#{ticket_id} {TICKETS[ticket_id][0]:20} {' -> '.join(steps)}")
    assert trace == {
        1: ["good", "delivered"],
        2: ["rejected", "good", "delivered"],
        3: ["crash", "good", "delivered"],
        4: ["tests fail", "tests fail", "tests fail", "escalated"],
    }
    assert sorted(branch for branch, _ in prs.created) == [
        f"airlock/ticket-{ticket_id}" for ticket_id in TICKETS
    ]
    assert store.live_run_ids() == set()
