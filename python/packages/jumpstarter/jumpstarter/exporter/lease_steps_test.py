"""next_step decides everything about a lease, so these tests walk every state a lease can reach."""

from collections.abc import Iterator
from dataclasses import replace
from itertools import product

import pytest

from jumpstarter.common import HOOK_WARNING_PREFIX, ExporterStatus, LeaseHookPhase
from jumpstarter.exporter.lease_steps import HookState, LeaseRecord, Step, next_step, reported_status

RUNNING = HookState(LeaseHookPhase.RUNNING)
SKIPPED = HookState(LeaseHookPhase.SKIPPED)
SUCCEEDED = HookState(LeaseHookPhase.SUCCEEDED)


def failed(on_failure: str) -> HookState:
    return HookState(LeaseHookPhase.FAILED, on_failure=on_failure, message="exit code 3")


OUTCOMES = [SKIPPED, SUCCEEDED, failed("warn"), failed("endLease"), failed("exit"), failed("")]
INPUTS = [
    {"held": held, "end_session": end_session, "stopping": stopping}
    for held, end_session, stopping in product((True, False), repeat=3)
]
ASSIGNED = {"held": True, "end_session": False, "stopping": False}


def results(step: Step, record: LeaseRecord) -> list[LeaseRecord]:
    """What the record can be once a step was performed."""
    match step:
        case Step.SET_UP:
            return [replace(record, before_lease=state) for state in [RUNNING, *OUTCOMES]]
        case Step.CLEAN_UP:
            return [replace(record, after_lease=state) for state in OUTCOMES]
        case Step.RELEASE:
            return [replace(record, release_requested=True)]
        case _:
            return [record]


def lifetimes(steps: tuple[Step, ...], record: LeaseRecord, previous: dict) -> Iterator[tuple[list, LeaseRecord, dict]]:
    """Every sequence of steps a lease can go through, however its inputs change on the way."""
    for inputs in INPUTS:
        # A lease does not come back, and a request to end or stop is not taken back.
        if (inputs["held"] and not previous["held"]) or any(
            previous[request] and not inputs[request] for request in ("end_session", "stopping")
        ):
            continue
        step = next_step(record, **inputs)
        if step is Step.CLOSE:
            yield [*steps, step], record, inputs
        elif steps and step is steps[-1]:
            continue  # waits for its inputs to change
        else:
            for result in results(step, record):
                yield from lifetimes((*steps, step), result, inputs)


ALL = list(lifetimes((), LeaseRecord(), ASSIGNED))


def test_steps_only_go_forward():
    for steps, _, _ in ALL:
        assert steps == sorted(set(steps))


def test_every_lease_that_was_set_up_is_cleaned_up():
    for steps, record, _ in ALL:
        assert (Step.SET_UP in steps) == (Step.CLEAN_UP in steps)
        assert Step.SET_UP not in steps or record.after_lease is not None


def test_a_lease_closes_only_when_it_ended_or_the_exporter_stops():
    for _, _, inputs in ALL:
        assert not inputs["held"] or inputs["stopping"]


def test_a_lease_is_released_only_for_a_hook_that_failed_with_end_lease():
    released = 0
    for steps, record, _ in ALL:
        if Step.RELEASE in steps:
            released += 1
            assert failed("endLease") in (record.before_lease, record.after_lease)
    assert released


def test_clients_are_not_served_after_a_setup_that_gives_up_the_lease():
    for steps, record, _ in ALL:
        if record.before_lease is not None and record.before_lease.on_failure in ("endLease", "exit"):
            assert Step.SERVE not in steps


@pytest.mark.parametrize("before", [SKIPPED, SUCCEEDED, failed("warn"), failed("")])
def test_a_lease_that_was_set_up_is_served_until_its_session_ends(before):
    record = LeaseRecord(before)
    assert next_step(record, held=True, end_session=False, stopping=False) is Step.SERVE
    assert next_step(record, held=True, end_session=True, stopping=False) is Step.CLEAN_UP


@pytest.mark.parametrize(
    ("before", "after", "status", "message"),
    [
        (SKIPPED, None, ExporterStatus.LEASE_READY, "Ready for commands"),
        (
            failed("warn"),
            None,
            ExporterStatus.LEASE_READY,
            f"{HOOK_WARNING_PREFIX}beforeLease hook warning: exit code 3",
        ),
        (failed(""), None, ExporterStatus.BEFORE_LEASE_HOOK_FAILED, "beforeLease hook failed: exit code 3"),
        (
            failed("exit"),
            SKIPPED,
            ExporterStatus.BEFORE_LEASE_HOOK_FAILED,
            "beforeLease hook failed (on_failure=exit, shutting down): exit code 3",
        ),
        (SUCCEEDED, SUCCEEDED, ExporterStatus.AVAILABLE, "Available for new lease"),
        (failed("warn"), SUCCEEDED, ExporterStatus.AVAILABLE, "Available for new lease"),
        (
            SUCCEEDED,
            failed("warn"),
            ExporterStatus.AVAILABLE,
            f"{HOOK_WARNING_PREFIX}afterLease hook warning: exit code 3",
        ),
        (
            SUCCEEDED,
            failed("endLease"),
            ExporterStatus.AFTER_LEASE_HOOK_FAILED,
            "afterLease hook failed (on_failure=endLease): exit code 3",
        ),
    ],
)
def test_reported_status_says_how_the_hooks_went(before, after, status, message):
    assert reported_status(LeaseRecord(before, after)) == (status, message)
