"""The controller's record of the hooks of an exporter's latest lease, which outlives the exporter process."""

from dataclasses import dataclass
from typing import Self

from jumpstarter_protocol import jumpstarter_pb2

from jumpstarter.common import LeaseHookPhase
from jumpstarter.exporter.lease_steps import HookState, HookType, LeaseRecord

_FAILURE_ACTIONS = {
    "": jumpstarter_pb2.LEASE_HOOK_FAILURE_ACTION_UNSPECIFIED,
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
        hooks = LeaseRecord(
            before_lease=_from_proto(record.before_lease) if record.HasField("before_lease") else None,
            after_lease=_from_proto(record.after_lease) if record.HasField("after_lease") else None,
        )
        return cls(record.lease_name, record.lease_uid, record.client_name, hooks)


def _from_proto(state: jumpstarter_pb2.LeaseHookState) -> HookState:
    return HookState(
        LeaseHookPhase(state.phase), _FAILURE_ACTION_NAMES[state.on_failure], state.message, state.attempts
    )


def update_request(
    lease_name: str, lease_uid: str, hook: HookType, state: HookState
) -> jumpstarter_pb2.UpdateLeaseHooksRequest:
    update = jumpstarter_pb2.LeaseHookState(
        phase=jumpstarter_pb2.LeaseHookPhase.ValueType(state.phase),
        on_failure=_FAILURE_ACTIONS[state.on_failure],
        message=state.message,
        attempts=state.attempts,
    )
    return jumpstarter_pb2.UpdateLeaseHooksRequest(lease_name=lease_name, lease_uid=lease_uid, **{hook: update})
