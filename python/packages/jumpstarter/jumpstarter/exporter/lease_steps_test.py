"""next_step decides everything about a lease, so these tests walk every state a lease can reach."""

import re
from collections.abc import Iterator
from dataclasses import dataclass, replace
from itertools import pairwise, product
from pathlib import Path

import pytest

from jumpstarter.common import HOOK_WARNING_PREFIX, ExporterStatus
from jumpstarter.config.exporter import HookInstanceConfigV1Alpha1
from jumpstarter.exporter.conftest import OUTCOMES, RUNNING, SKIPPED, SUCCEEDED, failed, record_of, results
from jumpstarter.exporter.lease_steps import (
    Failed,
    LeaseRecord,
    Running,
    Skipped,
    Step,
    StopMode,
    next_step,
    reported_status,
    start_hook,
)


@dataclass(frozen=True)
class Told:
    """What an exporter has been told, as far as next_step wants to know."""

    held: bool = True
    end_session: bool = False
    stop: StopMode = StopMode.NONE

    def next_step(self, record: LeaseRecord, *, resumable: bool) -> Step:
        return next_step(
            record, held=self.held, end_session=self.end_session, stop=self.stop, resumable=resumable
        )

    def can_follow(self, previous: "Told") -> bool:
        """A lease does not come back, and a request to end or stop is not taken back."""
        return (
            self.held <= previous.held and self.end_session >= previous.end_session and self.stop >= previous.stop
        )


ASSIGNED = Told()
EVERYTHING = [Told(*told) for told in product((True, False), (True, False), StopMode)]


@dataclass(frozen=True)
class Lifetime:
    steps: tuple[Step, ...]
    record: LeaseRecord
    told: Told
    resumable: bool

    @property
    def is_broken_off(self) -> bool:
        """Left to the next process, or to nobody if the stop is forced."""
        return self.told.stop is StopMode.FORCE or (self.resumable and self.told.stop is StopMode.NOW)


def lifetimes(
    resumable: bool, record: LeaseRecord, steps: tuple[Step, ...] = (), previous: Told = ASSIGNED
) -> Iterator[Lifetime]:
    """Everything a lease can go through from a record on, whatever the exporter is told on the way."""
    for told in filter(lambda told: told.can_follow(previous), EVERYTHING):
        step = told.next_step(record, resumable=resumable)
        if step is Step.CLOSE:
            yield Lifetime((*steps, step), record, told, resumable)
        elif steps and step is steps[-1]:
            continue  # waits to be told something else
        else:
            # A forced stop is all that makes a difference while the step is performed.
            for during in (told, replace(told, stop=StopMode.FORCE)):
                forced = during.stop is StopMode.FORCE
                for result in results(step, record, resumable=resumable, forced=forced):
                    yield from lifetimes(resumable, result, (*steps, step), during)


NEW = [lifetime for resumable in (False, True) for lifetime in lifetimes(resumable, record_of())]
LEFT_BEHIND = {
    record_of(before, after)
    for before in [RUNNING, *OUTCOMES]
    for after in [None, *([RUNNING, *OUTCOMES] if before is not RUNNING else [])]
}
RESUMED = [lifetime for record in LEFT_BEHIND for lifetime in lifetimes(True, record)]


HOOKS_DOC = Path(__file__).parents[5] / "docs/source/introduction/hooks.md"


def test_documented_diagram_has_the_moves_that_a_lease_can_make():
    # A lease that is closed at once is not drawn: there was nothing to do for it.
    paths = [("[*]", *(step.name for step in lifetime.steps)) for lifetime in NEW + RESUMED if len(lifetime.steps) > 1]
    moves = {move for path in paths for move in pairwise(path)}
    diagram = HOOKS_DOC.read_text().split("stateDiagram-v2")[1].split("```")[0]
    drawn = {move for move in re.findall(r"(\S+) --> (\w+)", diagram) if move[1] in Step.__members__}
    assert drawn == moves, "the steps should have these arrows:\n" + "\n".join(f"{a} --> {b}" for a, b in sorted(moves))


def test_steps_only_go_forward():
    for lifetime in NEW + RESUMED:
        assert list(lifetime.steps) == sorted(set(lifetime.steps))


def test_every_lease_that_was_set_up_is_cleaned_up_unless_a_stop_breaks_it_off():
    for lifetime in NEW + RESUMED:
        if lifetime.record.before_lease is not None and not lifetime.is_broken_off:
            assert lifetime.record.after_lease is not None


def test_hooks_that_finished_do_not_run_again():
    for record in LEFT_BEHIND:
        steps = {step for lifetime in lifetimes(True, record) for step in lifetime.steps}
        assert (Step.SET_UP in steps) == (record.before_lease == RUNNING)
        assert (Step.CLEAN_UP in steps) == (record.after_lease in (None, RUNNING))


def test_a_lease_closes_only_when_it_is_gone_or_the_exporter_stops():
    for lifetime in NEW + RESUMED:
        assert not lifetime.told.held or lifetime.told.stop >= StopMode.NOW or lifetime.record.refused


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
        for lifetime in lifetimes(True, record_of(before, refused=True)):
            assert not {Step.SET_UP, Step.SERVE} & set(lifetime.steps)


def test_a_lease_is_closed_after_its_cleanup_if_the_controller_refused_a_change_to_its_record():
    for before, after in product(OUTCOMES, [RUNNING, *OUTCOMES]):
        assert ASSIGNED.next_step(record_of(before, after, refused=True), resumable=True) is Step.CLOSE


@pytest.mark.parametrize("before", [SKIPPED, SUCCEEDED, failed("warn"), failed(None)])
def test_a_lease_that_was_set_up_is_served_until_its_session_ends(before):
    record = record_of(before)
    assert ASSIGNED.next_step(record, resumable=True) is Step.SERVE
    assert Told(end_session=True).next_step(record, resumable=True) is Step.CLEAN_UP


@pytest.mark.parametrize("held", [True, False])
def test_a_cut_off_hook_is_taken_up_again(held):
    def step(before, after=None):
        return Told(held=held).next_step(record_of(before, after), resumable=True)

    assert step(RUNNING) is (Step.SET_UP if held else Step.CLEAN_UP)
    assert step(SUCCEEDED, RUNNING) is Step.CLEAN_UP


CUT_OFF = "beforeLease hook did not finish: it was cut off by"


@pytest.mark.parametrize(
    ("cut_off", "config", "expected"),
    [
        (None, {}, Running(attempts=1)),
        (1, {}, Running(attempts=2)),
        (2, {}, Running(attempts=3)),
        (3, {"on_failure": "endLease"}, Failed(f"{CUT_OFF} 3 exporter restarts", "endLease", attempts=3)),
        (None, {"on_interrupt": "fail"}, Running(attempts=1)),
        (1, {"on_interrupt": "fail"}, Failed(f"{CUT_OFF} an exporter restart", "warn", attempts=1)),
        (None, None, Skipped("no beforeLease hook configured", attempts=1)),
        (2, None, Skipped("no beforeLease hook configured", attempts=2)),
    ],
)
def test_how_a_hook_starts(cut_off, config, expected):
    record = record_of(Running(attempts=cut_off) if cut_off else None)
    hook = HookInstanceConfigV1Alpha1(script="true", **config) if config is not None else None
    assert start_hook("before_lease", record, hook, has_client=True) == expected


@pytest.mark.parametrize("has_client", [True, False])
@pytest.mark.parametrize("before", OUTCOMES)
def test_cleanup_runs_unless_setup_gave_up_or_there_was_no_client(before, has_client):
    hook = HookInstanceConfigV1Alpha1(script="true")
    state = start_hook("after_lease", record_of(before), hook, has_client=has_client)
    runs = has_client and before not in (failed("endLease"), failed("exit"))
    assert isinstance(state, Running if runs else Skipped)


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
        (failed(None), None, ExporterStatus.BEFORE_LEASE_HOOK_FAILED, "beforeLease hook failed: exit code 3"),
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
    hooks = [replace(hook, message="exit code 3") if isinstance(hook, Failed) else hook for hook in (before, after)]
    assert reported_status(record_of(*hooks)) == (status, message)
