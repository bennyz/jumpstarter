"""Decide what a lease needs next, from what has been done for it and what it is told.

next_step is the whole lifecycle of a lease. It holds no state and does no I/O: the
lifecycle (lifecycle.py) performs the step it names, writes down the result in the
LeaseRecord, and asks again. A step never comes back once the lease is past it.

An exporter that restarts goes on with a lease in the same way. It only starts with the
record the controller kept, in which a hook that was cut off is still running.
"""

from dataclasses import dataclass
from enum import IntEnum
from typing import Literal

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


@dataclass(frozen=True)
class HookState:
    """How far one hook of a lease got."""

    phase: LeaseHookPhase
    on_failure: str = ""
    """What a failed hook leads to: 'warn', 'endLease' or 'exit'; empty if it failed before its script ran."""
    message: str = ""
    attempts: int = 1
    """Times it was started; more than one if an exporter restart cut it off."""

    def __str__(self) -> str:
        details = [self.on_failure] if self.on_failure else []
        if self.attempts > 1:
            details.append(f"attempt {self.attempts}")
        return f"{self.phase.name}({', '.join(details)})" if details else self.phase.name

    @property
    def finished(self) -> bool:
        """False for a hook that is running, or that was cut off."""
        return self.phase != LeaseHookPhase.RUNNING

    @property
    def failed(self) -> bool:
        """Whether it failed in a way that is not only a warning."""
        return self.phase == LeaseHookPhase.FAILED and self.on_failure != "warn"

    @property
    def gives_up_lease(self) -> bool:
        """Whether its failure says that this lease is over for the exporter."""
        return self.failed and self.on_failure in ("endLease", "exit")

    @property
    def warning(self) -> str:
        return self.message if self.phase == LeaseHookPhase.FAILED and self.on_failure == "warn" else ""


@dataclass(frozen=True)
class LeaseRecord:
    """What has been done for a lease. A hook that has not started is None."""

    before_lease: HookState | None = None
    after_lease: HookState | None = None
    release_requested: bool = False
    refused: bool = False
    """The controller did not take a change to the record, so the lease is no longer this exporter's."""

    def __str__(self) -> str:
        flags = [flag for flag in ("release_requested", "refused") if getattr(self, flag)]
        return " ".join([f"before={self.before_lease}", f"after={self.after_lease}", *flags])

    @property
    def setup_gave_up(self) -> bool:
        return self.before_lease is not None and self.before_lease.gives_up_lease

    @property
    def board_is_unknown(self) -> bool:
        """Whether cleanup failed in a way that its onFailure does not cover."""
        return self.after_lease is not None and self.after_lease.failed and not self.after_lease.gives_up_lease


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


def next_step(record: LeaseRecord, *, held: bool, end_session: bool, stop: StopMode, resumable: bool) -> Step:
    """The step a lease needs now.

    held: the lease is still assigned to this exporter
    end_session: its client is done with it
    resumable: the controller has the record too, so the next exporter process can go on from here
    """
    before, after = record.before_lease, record.after_lease
    stopping = stop is StopMode.NOW
    if stop is StopMode.FORCE or (stopping and resumable):
        return Step.CLOSE
    held = held and not record.refused
    if before is None:
        return Step.SET_UP if held and not stopping else Step.CLOSE
    if after is None and held and not stopping:
        if not before.finished:
            return Step.SET_UP
        if not end_session and not record.setup_gave_up:
            return Step.SERVE
    if after is None or not (after.finished or record.refused):
        return Step.CLEAN_UP
    if not held or stopping:
        return Step.CLOSE
    if "endLease" in (before.on_failure, after.on_failure) and not record.release_requested:
        return Step.RELEASE
    return Step.HOLD


def start_hook(
    hook: HookType, record: LeaseRecord, config: HookInstanceConfigV1Alpha1 | None, *, has_client: bool
) -> HookState:
    """The state a hook enters when its turn comes: running, or finished if it is not to run."""
    cut_off: HookState | None = getattr(record, hook)
    attempts = cut_off.attempts if cut_off is not None else 0

    def skipped(why: str) -> HookState:
        return HookState(LeaseHookPhase.SKIPPED, message=why, attempts=max(attempts, 1))

    if hook == "after_lease" and record.setup_gave_up:
        return skipped("beforeLease hook failed")
    if hook == "after_lease" and not has_client:
        return skipped("no client used the lease")
    if config is None:
        return skipped(f"no {HOOK_NAMES[hook]} hook configured")
    if cut_off is None or (config.on_interrupt == "rerun" and attempts < MAX_HOOK_ATTEMPTS):
        return HookState(LeaseHookPhase.RUNNING, attempts=attempts + 1)
    cause = "an exporter restart" if attempts == 1 else f"{attempts} exporter restarts"
    message = f"{HOOK_NAMES[hook]} hook did not finish: it was cut off by {cause}"
    return HookState(LeaseHookPhase.FAILED, config.on_failure, message, attempts)


def reported_status(record: LeaseRecord) -> tuple[ExporterStatus, str]:
    """The status that tells clients and the controller how the lease's hooks went."""
    before, after = record.before_lease, record.after_lease
    if after is not None and not after.finished:
        return ExporterStatus.AFTER_LEASE_HOOK, "Running afterLease hook"
    if after is None and before is not None and not before.finished:
        return ExporterStatus.BEFORE_LEASE_HOOK, "Running beforeLease hook"
    if before is not None and record.setup_gave_up:
        return ExporterStatus.BEFORE_LEASE_HOOK_FAILED, _failure("beforeLease", before)
    if after is not None:
        if after.failed:
            return ExporterStatus.AFTER_LEASE_HOOK_FAILED, _failure("afterLease", after)
        return ExporterStatus.AVAILABLE, _success("afterLease", after, "Available for new lease")
    if before is not None and before.failed:
        return ExporterStatus.BEFORE_LEASE_HOOK_FAILED, _failure("beforeLease", before)
    return ExporterStatus.LEASE_READY, _success("beforeLease", before, "Ready for commands")


def _success(name: str, state: HookState | None, message: str) -> str:
    if state is not None and state.warning:
        return f"{HOOK_WARNING_PREFIX}{name} hook warning: {state.warning}"
    return message


def _failure(name: str, state: HookState) -> str:
    policy = {"endLease": " (on_failure=endLease)", "exit": " (on_failure=exit, shutting down)"}
    return f"{name} hook failed{policy.get(state.on_failure, '')}: {state.message}"
