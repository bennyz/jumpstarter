import pytest
from jumpstarter_protocol import jumpstarter_pb2

from jumpstarter.exporter.hook_record import HookRecord, update_request
from jumpstarter.exporter.lease_steps import Failed, Running, Skipped, Succeeded

FAILED = {"phase": "LEASE_HOOK_PHASE_FAILED", "attempts": 1, "message": "exit code 3"}


@pytest.mark.parametrize(
    ("state", "stored"),
    [
        (Running(attempts=2), {"phase": "LEASE_HOOK_PHASE_RUNNING", "attempts": 2}),
        (Succeeded(attempts=3), {"phase": "LEASE_HOOK_PHASE_SUCCEEDED", "attempts": 3}),
        (Skipped("no client"), {"phase": "LEASE_HOOK_PHASE_SKIPPED", "attempts": 1, "message": "no client"}),
        (Failed("exit code 3", None), FAILED),
        (Failed("exit code 3", "warn"), {**FAILED, "on_failure": "LEASE_HOOK_FAILURE_ACTION_WARN"}),
        (Failed("exit code 3", "endLease"), {**FAILED, "on_failure": "LEASE_HOOK_FAILURE_ACTION_END_LEASE"}),
        (Failed("exit code 3", "exit"), {**FAILED, "on_failure": "LEASE_HOOK_FAILURE_ACTION_EXIT"}),
    ],
)
def test_next_exporter_process_reads_back_what_this_one_recorded(state, stored):
    hook = jumpstarter_pb2.LeaseHookState(**stored)
    assert update_request("A", "uid-A", "before_lease", state) == jumpstarter_pb2.UpdateLeaseHooksRequest(
        lease_name="A", lease_uid="uid-A", before_lease=hook
    )
    record = jumpstarter_pb2.LeaseHooks(lease_name="A", lease_uid="uid-A", client_name="alice", before_lease=hook)
    assert HookRecord.from_proto(record).hooks.before_lease == state
