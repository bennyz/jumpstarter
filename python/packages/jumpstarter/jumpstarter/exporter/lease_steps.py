"""Decide what a lease needs next, from what has been done for it and what it is told.

next_step is the whole lifecycle of a lease. It holds no state and does no I/O: the
lifecycle (lifecycle.py) performs the step it names, writes down the result in the
LeaseRecord, and asks again. A step never comes back once the lease is past it.
"""

from dataclasses import dataclass
from enum import IntEnum

from jumpstarter.common import HOOK_WARNING_PREFIX, ExporterStatus, LeaseHookPhase


@dataclass(frozen=True)
class HookState:
    """How far one hook of a lease got."""

    phase: LeaseHookPhase
    on_failure: str = ""
    """What a failed hook leads to: 'warn', 'endLease' or 'exit'; empty if it failed before its script ran."""
    message: str = ""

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

    @property
    def setup_gave_up(self) -> bool:
        return self.before_lease is not None and self.before_lease.gives_up_lease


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


def next_step(record: LeaseRecord, *, held: bool, end_session: bool, stopping: bool) -> Step:
    """The step a lease needs now.

    held: the lease is still assigned to this exporter
    end_session: its client is done with it
    stopping: the exporter stops without waiting for the lease to end
    """
    before, after = record.before_lease, record.after_lease
    if before is None:
        return Step.SET_UP if held and not stopping else Step.CLOSE
    if after is None or not after.finished:
        if held and not stopping and not end_session and before.finished and not record.setup_gave_up:
            return Step.SERVE
        return Step.CLEAN_UP
    if not held or stopping:
        return Step.CLOSE
    if "endLease" in (before.on_failure, after.on_failure) and not record.release_requested:
        return Step.RELEASE
    return Step.HOLD


def reported_status(record: LeaseRecord) -> tuple[ExporterStatus, str]:
    """The status that tells clients and the controller how the lease's hooks went."""
    before, after = record.before_lease, record.after_lease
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
