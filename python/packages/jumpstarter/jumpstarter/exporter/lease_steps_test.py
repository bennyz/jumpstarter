"""next_step decides everything about a lease, so these tests walk every state a lease can reach."""

from collections.abc import Iterator
from dataclasses import dataclass, replace
from itertools import product

import pytest

from jumpstarter.common import HOOK_WARNING_PREFIX, ExporterStatus, LeaseHookPhase
from jumpstarter.config.exporter import HookInstanceConfigV1Alpha1
from jumpstarter.exporter.lease_steps import HookState, LeaseRecord, Step, next_step, reported_status, start_hook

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


@dataclass(frozen=True)
class Lifetime:
    steps: tuple[Step, ...]
    record: LeaseRecord
    inputs: dict
    resumable: bool

    @property
    def is_left_to_the_next_process(self) -> bool:
        return self.resumable and self.inputs["stopping"]


def results(step: Step, record: LeaseRecord, inputs: dict, resumable: bool) -> list[LeaseRecord]:
    """What the record can be once a step was performed."""
    match step:
        case Step.SET_UP | Step.CLEAN_UP:
            hook = "before_lease" if step is Step.SET_UP else "after_lease"
            done = [replace(record, **{hook: state}) for state in OUTCOMES]
            if resumable:
                done += [replace(record, **{hook: state}, refused=True) for state in [RUNNING, *OUTCOMES]]
            elif step is Step.SET_UP:
                done += [replace(record, before_lease=RUNNING)] if inputs["stopping"] else []
            return done
        case Step.RELEASE:
            return [replace(record, release_requested=True)]
        case _:
            return [record]


def lifetimes(
    resumable: bool, record: LeaseRecord, steps: tuple[Step, ...] = (), previous: dict = ASSIGNED
) -> Iterator[Lifetime]:
    """Everything a lease can go through from a record on, however its inputs change on the way."""
    for inputs in INPUTS:
        # A lease does not come back, and a request to end or stop is not taken back.
        if (inputs["held"] and not previous["held"]) or any(
            previous[request] and not inputs[request] for request in ("end_session", "stopping")
        ):
            continue
        step = next_step(record, **inputs, resumable=resumable)
        if step is Step.CLOSE:
            yield Lifetime((*steps, step), record, inputs, resumable)
        elif steps and step is steps[-1]:
            continue  # waits for its inputs to change
        else:
            # The exporter can be told to stop while it performs the step.
            for during in (inputs, {**inputs, "stopping": True}):
                for result in results(step, record, during, resumable):
                    yield from lifetimes(resumable, result, (*steps, step), during)


NEW = [lifetime for resumable in (False, True) for lifetime in lifetimes(resumable, LeaseRecord())]
LEFT_BEHIND = {
    LeaseRecord(before, after)
    for before in [RUNNING, *OUTCOMES]
    for after in [None, *([RUNNING, *OUTCOMES] if before is not RUNNING else [])]
}
RESUMED = [lifetime for record in LEFT_BEHIND for lifetime in lifetimes(True, record)]


def test_steps_only_go_forward():
    for lifetime in NEW + RESUMED:
        assert list(lifetime.steps) == sorted(set(lifetime.steps))


def test_every_lease_that_was_set_up_is_cleaned_up_or_left_to_the_next_process():
    for lifetime in NEW + RESUMED:
        if lifetime.record.before_lease is not None and not lifetime.is_left_to_the_next_process:
            assert lifetime.record.after_lease is not None


def test_hooks_that_finished_do_not_run_again():
    for record in LEFT_BEHIND:
        steps = {step for lifetime in lifetimes(True, record) for step in lifetime.steps}
        assert (Step.SET_UP in steps) == (record.before_lease == RUNNING)
        assert (Step.CLEAN_UP in steps) == (record.after_lease in (None, RUNNING))


def test_a_lease_closes_only_when_it_is_gone_or_the_exporter_stops():
    for lifetime in NEW + RESUMED:
        assert not lifetime.inputs["held"] or lifetime.inputs["stopping"] or lifetime.record.refused


def test_a_lease_is_released_only_for_a_hook_that_failed_with_end_lease():
    released = [lifetime for lifetime in NEW + RESUMED if Step.RELEASE in lifetime.steps]
    assert released
    for lifetime in released:
        assert failed("endLease") in (lifetime.record.before_lease, lifetime.record.after_lease)


def test_clients_are_not_served_after_a_setup_that_gives_up_the_lease():
    for lifetime in NEW + RESUMED:
        if lifetime.record.setup_gave_up:
            assert Step.SERVE not in lifetime.steps


def test_clients_are_not_served_once_the_controller_refused_the_setup():
    for before in [RUNNING, *OUTCOMES]:
        for lifetime in lifetimes(True, LeaseRecord(before, refused=True)):
            assert not {Step.SET_UP, Step.SERVE} & set(lifetime.steps)


@pytest.mark.parametrize("before", [SKIPPED, SUCCEEDED, failed("warn"), failed("")])
def test_a_lease_that_was_set_up_is_served_until_its_session_ends(before):
    record = LeaseRecord(before)
    assert next_step(record, held=True, end_session=False, stopping=False, resumable=True) is Step.SERVE
    assert next_step(record, held=True, end_session=True, stopping=False, resumable=True) is Step.CLEAN_UP


@pytest.mark.parametrize("held", [True, False])
def test_a_cut_off_hook_is_taken_up_again(held):
    def step(before, after=None):
        return next_step(LeaseRecord(before, after), held=held, end_session=False, stopping=False, resumable=True)

    assert step(RUNNING) is (Step.SET_UP if held else Step.CLEAN_UP)
    assert step(SUCCEEDED, RUNNING) is Step.CLEAN_UP


@pytest.mark.parametrize(
    ("cut_off", "config", "expected"),
    [
        (None, {}, (LeaseHookPhase.RUNNING, "", 1)),
        (1, {}, (LeaseHookPhase.RUNNING, "", 2)),
        (2, {}, (LeaseHookPhase.RUNNING, "", 3)),
        (3, {"on_failure": "endLease"}, (LeaseHookPhase.FAILED, "endLease", 3)),
        (None, {"on_interrupt": "fail"}, (LeaseHookPhase.RUNNING, "", 1)),
        (1, {"on_interrupt": "fail"}, (LeaseHookPhase.FAILED, "warn", 1)),
        (None, None, (LeaseHookPhase.SKIPPED, "", 1)),
        (2, None, (LeaseHookPhase.SKIPPED, "", 2)),
    ],
)
def test_how_a_hook_starts(cut_off, config, expected):
    previous = HookState(LeaseHookPhase.RUNNING, attempts=cut_off) if cut_off else None
    hook = HookInstanceConfigV1Alpha1(script="true", **config) if config is not None else None
    state = start_hook("beforeLease", previous, hook)
    assert (state.phase, state.on_failure, state.attempts) == expected


@pytest.mark.parametrize(
    ("before", "after", "status", "message"),
    [
        (RUNNING, None, ExporterStatus.BEFORE_LEASE_HOOK, "Running beforeLease hook"),
        (SKIPPED, None, ExporterStatus.LEASE_READY, "Ready for commands"),
        (SUCCEEDED, RUNNING, ExporterStatus.AFTER_LEASE_HOOK, "Running afterLease hook"),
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
