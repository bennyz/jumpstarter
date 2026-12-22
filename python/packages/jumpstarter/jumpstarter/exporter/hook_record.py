"""The controller's record of the hooks of an exporter's latest lease, which outlives the exporter process."""

from dataclasses import dataclass
from typing import Self

from jumpstarter_protocol import jumpstarter_pb2

from jumpstarter.common import LeaseHookPhase
from jumpstarter.exporter.lease_steps import (
    Failed,
    HookState,
    HookType,
    LeaseRecord,
    NotSetUp,
    OnFailure,
    Running,
    Skipped,
    Succeeded,
    with_hook,
)

_FAILURE_ACTIONS: dict[OnFailure | None, jumpstarter_pb2.LeaseHookFailureAction.ValueType] = {
    None: jumpstarter_pb2.LEASE_HOOK_FAILURE_ACTION_UNSPECIFIED,
    "warn": jumpstarter_pb2.LEASE_HOOK_FAILURE_ACTION_WARN,
    "endLease": jumpstarter_pb2.LEASE_HOOK_FAILURE_ACTION_END_LEASE,
    "exit": jumpstarter_pb2.LEASE_HOOK_FAILURE_ACTION_EXIT,
}
_FAILURE_ACTION_NAMES = {action: name for name, action in _FAILURE_ACTIONS.items()}


@dataclass(frozen=True)
class HookRecord:
    lease_name: str
    lease_uid: str
    client_name: str
    hooks: LeaseRecord
    """Empty if no hook was started for the lease."""

    def __str__(self) -> str:
        return f"{self.lease_name or '-'} {self.hooks}"

    @classmethod
    def from_proto(cls, record: jumpstarter_pb2.LeaseHooks) -> Self:
        hooks: LeaseRecord = NotSetUp()
        if record.HasField("before_lease"):
            hooks = with_hook(hooks, "before_lease", _from_proto(record.before_lease))
        if record.HasField("after_lease"):
            hooks = with_hook(hooks, "after_lease", _from_proto(record.after_lease))
        return cls(record.lease_name, record.lease_uid, record.client_name, hooks)


def _from_proto(state: jumpstarter_pb2.LeaseHookState) -> HookState:
    match LeaseHookPhase(state.phase):
        case LeaseHookPhase.RUNNING:
            return Running(attempts=state.attempts)
        case LeaseHookPhase.SUCCEEDED:
            return Succeeded(attempts=state.attempts)
        case LeaseHookPhase.SKIPPED:
            return Skipped(state.message, attempts=state.attempts)
        case LeaseHookPhase.FAILED:
            return Failed(state.message, _FAILURE_ACTION_NAMES[state.on_failure], attempts=state.attempts)


def update_request(
    lease_name: str, lease_uid: str, hook: HookType, state: HookState
) -> jumpstarter_pb2.UpdateLeaseHooksRequest:
    update = jumpstarter_pb2.LeaseHookState(
        phase=jumpstarter_pb2.LeaseHookPhase.ValueType(state.phase), attempts=state.attempts
    )
    if isinstance(state, Skipped | Failed):
        update.message = state.message
    if isinstance(state, Failed):
        update.on_failure = _FAILURE_ACTIONS[state.on_failure]
    return jumpstarter_pb2.UpdateLeaseHooksRequest(lease_name=lease_name, lease_uid=lease_uid, **{hook: update})
