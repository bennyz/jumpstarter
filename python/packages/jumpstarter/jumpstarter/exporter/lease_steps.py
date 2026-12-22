"""Decide what a lease needs next, from what has been done for it and what it is told.

next_step is the whole lifecycle of a lease. It holds no state and does no I/O: the
lifecycle (lifecycle.py) performs the step it names, writes down the result in the
LeaseRecord, and asks again. A step never comes back once the lease is past it.

An exporter that restarts goes on with a lease in the same way. It only starts with the
record the controller kept, in which a hook that was cut off is still running.
"""

from dataclasses import dataclass, field
from enum import IntEnum
from typing import ClassVar, Literal, assert_never

from jumpstarter.common import HOOK_WARNING_PREFIX, ExporterStatus, LeaseHookPhase
from jumpstarter.config.exporter import MAX_HOOK_ATTEMPTS, HookInstanceConfigV1Alpha1

HookType = Literal["before_lease", "after_lease"]
HOOK_NAMES: dict[HookType, str] = {"before_lease": "beforeLease", "after_lease": "afterLease"}


class StopMode(IntEnum):
    """How urgently the exporter is to stop. It only gets more urgent."""

    NONE = 0
    DRAIN = 1
    """Once the lease has ended."""
    NOW = 2
    """Without waiting for the lease to end. A step that is being performed gets the stop grace."""
    FORCE = 3
    """At once: the stop grace is over, or the exporter was told to stop a second time."""

    def __str__(self) -> str:
        return self.name


type OnFailure = Literal["warn", "endLease", "exit"]


@dataclass(frozen=True)
class _Hook:
    """How far one hook of a lease got."""

    attempts: int = field(default=1, kw_only=True)
    """Times it was started; more than one if an exporter restart cut it off."""


@dataclass(frozen=True)
class Running(_Hook):
    """Started, and either still running or cut off."""

    phase: ClassVar = LeaseHookPhase.RUNNING


@dataclass(frozen=True)
class Succeeded(_Hook):
    phase: ClassVar = LeaseHookPhase.SUCCEEDED


@dataclass(frozen=True)
class Skipped(_Hook):
    phase: ClassVar = LeaseHookPhase.SKIPPED
    message: str
    """Why it is not run."""


@dataclass(frozen=True)
class Failed(_Hook):
    phase: ClassVar = LeaseHookPhase.FAILED
    message: str
    on_failure: OnFailure | None
    """What the failure leads to; None if it failed before its script ran."""

    @property
    def gives_up_lease(self) -> bool:
        """Whether the failure says that this lease is over for the exporter."""
        return self.on_failure in ("endLease", "exit")


type Finished = Succeeded | Skipped | Failed
type HookState = Running | Finished


@dataclass(frozen=True)
class _Record:
    """What has been done for a lease. A hook that has not started is None."""

    before_lease: HookState | None
    after_lease: HookState | None
    refused: bool = field(default=False, kw_only=True)
    """The controller did not take a change to the record, so the lease is no longer this exporter's."""

    def __str__(self) -> str:
        flags = [flag for flag in ("release_requested", "refused") if getattr(self, flag, False)]
        return " ".join([f"before={_outline(self.before_lease)}", f"after={_outline(self.after_lease)}", *flags])

    @property
    def setup_gave_up(self) -> bool:
        return isinstance(self.before_lease, Failed) and self.before_lease.gives_up_lease

    @property
    def board_is_unknown(self) -> bool:
        """Whether cleanup failed in a way that its onFailure does not cover."""
        return isinstance(self.after_lease, Failed) and self.after_lease.on_failure is None


@dataclass(frozen=True)
class NotSetUp(_Record):
    before_lease: None = None
    after_lease: None = None


@dataclass(frozen=True)
class SettingUp(_Record):
    before_lease: Running
    after_lease: None = None


@dataclass(frozen=True)
class SetUp(_Record):
    before_lease: Finished
    after_lease: None = None


@dataclass(frozen=True)
class CleaningUp(_Record):
    before_lease: Finished
    after_lease: Running


@dataclass(frozen=True)
class CleanedUp(_Record):
    before_lease: Finished
    after_lease: Finished
    release_requested: bool = field(default=False, kw_only=True)


type LeaseRecord = NotSetUp | SettingUp | SetUp | CleaningUp | CleanedUp
"""Every record there can be: a cleanup starts only once setup has finished."""


def with_hook(record: LeaseRecord, hook: HookType, state: HookState) -> LeaseRecord:
    """The record once one of its hooks got this far."""
    if hook == "before_lease":
        if isinstance(state, Running):
            return SettingUp(state, refused=record.refused)
        return SetUp(state, refused=record.refused)
    assert isinstance(record, SetUp | CleaningUp), "cleanup starts only once setup has finished"
    if isinstance(state, Running):
        return CleaningUp(record.before_lease, state, refused=record.refused)
    return CleanedUp(record.before_lease, state, refused=record.refused)


def _outline(hook: HookState | None) -> str:
    if hook is None:
        return "None"
    details: list[str] = [hook.on_failure] if isinstance(hook, Failed) and hook.on_failure is not None else []
    if hook.attempts > 1:
        details.append(f"attempt {hook.attempts}")
    return f"{hook.phase.name}({', '.join(details)})" if details else hook.phase.name


class Step(IntEnum):
    """The steps of a lease, in order. Any of them can be left out."""

    SET_UP = 1
    """Run the beforeLease hook."""
    SERVE = 2
    """Let the client use the board, until the lease or the session ends."""
    CLEAN_UP = 3
    """Run the afterLease hook, or write down why it does not run."""
    RELEASE = 4
    """Ask the controller to end the lease."""
    HOLD = 5
    """Keep the session for its final status and logs, until the lease ends."""
    CLOSE = 6
    """Nothing is left to do."""


type OpenStep = Literal[Step.SET_UP, Step.SERVE, Step.CLEAN_UP, Step.RELEASE, Step.HOLD]
"""A step that there is something to do for."""


def next_step(record: LeaseRecord, *, held: bool, end_session: bool, stop: StopMode, resumable: bool) -> Step:
    """The step a lease needs now.

    held: the lease is still assigned to this exporter
    end_session: its client is done with it
    resumable: the controller has the record too, so the next exporter process can go on from here
    """
    if stop is StopMode.FORCE or (stop is StopMode.NOW and resumable):
        return Step.CLOSE
    goes_on = held and not record.refused and stop is not StopMode.NOW
    match record:
        case NotSetUp():
            return Step.SET_UP if goes_on else Step.CLOSE
        case SettingUp():
            return Step.SET_UP if goes_on else Step.CLEAN_UP
        case SetUp():
            return Step.SERVE if goes_on and not end_session and not record.setup_gave_up else Step.CLEAN_UP
        case CleaningUp():
            return Step.CLOSE if record.refused else Step.CLEAN_UP
        case CleanedUp():
            if not goes_on:
                return Step.CLOSE
            ends_lease = any(
                isinstance(hook, Failed) and hook.on_failure == "endLease"
                for hook in (record.before_lease, record.after_lease)
            )
            return Step.RELEASE if ends_lease and not record.release_requested else Step.HOLD
        case _:
            assert_never(record)


def start_hook(
    hook: HookType, record: LeaseRecord, config: HookInstanceConfigV1Alpha1 | None, *, has_client: bool
) -> Running | Skipped | Failed:
    """The state a hook enters when its turn comes: running, or finished if it is not to run."""
    cut_off = record.before_lease if hook == "before_lease" else record.after_lease
    attempts = cut_off.attempts if cut_off is not None else 0

    def skipped(why: str) -> Skipped:
        return Skipped(why, attempts=max(attempts, 1))

    if hook == "after_lease" and record.setup_gave_up:
        return skipped("beforeLease hook failed")
    if hook == "after_lease" and not has_client:
        return skipped("no client used the lease")
    if config is None:
        return skipped(f"no {HOOK_NAMES[hook]} hook configured")
    if cut_off is None or (config.on_interrupt == "rerun" and attempts < MAX_HOOK_ATTEMPTS):
        return Running(attempts=attempts + 1)
    cause = "an exporter restart" if attempts == 1 else f"{attempts} exporter restarts"
    message = f"{HOOK_NAMES[hook]} hook did not finish: it was cut off by {cause}"
    return Failed(message, config.on_failure, attempts=attempts)


def reported_status(record: LeaseRecord) -> tuple[ExporterStatus, str]:
    """The status that tells clients and the controller how the lease's hooks went."""
    match record:
        case NotSetUp() | SettingUp():
            return ExporterStatus.BEFORE_LEASE_HOOK, "Running beforeLease hook"
        case CleaningUp():
            return ExporterStatus.AFTER_LEASE_HOOK, "Running afterLease hook"
        case SetUp():
            return _outcome("before_lease", record.before_lease)
        case CleanedUp():
            if record.setup_gave_up:
                return _outcome("before_lease", record.before_lease)
            return _outcome("after_lease", record.after_lease)
        case _:
            assert_never(record)


def _outcome(hook: HookType, state: Finished) -> tuple[ExporterStatus, str]:
    if hook == "before_lease":
        done = ExporterStatus.LEASE_READY, "Ready for commands"
        failed = ExporterStatus.BEFORE_LEASE_HOOK_FAILED
    else:
        done = ExporterStatus.AVAILABLE, "Available for new lease"
        failed = ExporterStatus.AFTER_LEASE_HOOK_FAILED
    if not isinstance(state, Failed):
        return done
    match state.on_failure:
        case "warn":
            return done[0], f"{HOOK_WARNING_PREFIX}{HOOK_NAMES[hook]} hook warning: {state.message}"
        case "endLease":
            policy = " (on_failure=endLease)"
        case "exit":
            policy = " (on_failure=exit, shutting down)"
        case None:
            policy = ""
    return failed, f"{HOOK_NAMES[hook]} hook failed{policy}: {state.message}"
