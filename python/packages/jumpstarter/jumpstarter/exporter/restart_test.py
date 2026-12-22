"""A lease that outlives the exporter process that served it, seen from outside. See the lab in conftest.py."""

import grpc
import pytest
from anyio import create_task_group, sleep
from jumpstarter_protocol import jumpstarter_pb2

from jumpstarter.common import HOOK_WARNING_PREFIX, ExporterStatus, LeaseHookPhase
from jumpstarter.exporter.conftest import TIMEOUT

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.parametrize("lab", [True], ids=["records"], indirect=True),
]


@pytest.fixture
def quick_retries(monkeypatch):
    monkeypatch.setattr("jumpstarter.exporter.exporter._RPC_BACKOFF_BASE", 0.02)


def hook(phase, attempts=1, on_failure=jumpstarter_pb2.LEASE_HOOK_FAILURE_ACTION_UNSPECIFIED, message=""):
    return jumpstarter_pb2.LeaseHookState(
        phase=phase.value, attempts=attempts, on_failure=on_failure, message=message
    )


def failed(action):
    return hook(LeaseHookPhase.FAILED, on_failure=action, message="exit code 3")


RUNNING = hook(LeaseHookPhase.RUNNING)
SUCCEEDED = hook(LeaseHookPhase.SUCCEEDED)
WARN = failed(jumpstarter_pb2.LEASE_HOOK_FAILURE_ACTION_WARN)
END_LEASE = failed(jumpstarter_pb2.LEASE_HOOK_FAILURE_ACTION_END_LEASE)
EXIT = failed(jumpstarter_pb2.LEASE_HOOK_FAILURE_ACTION_EXIT)


async def _stop(lab, run, serving):
    run.exporter.stop(should_unregister=True)


async def _cancel(lab, run, serving):
    serving.cancel()


async def _lose_the_controller(lab, run, serving):
    lab.controller.fail("Status", grpc.StatusCode.UNAUTHENTICATED)


@pytest.mark.parametrize("end_process", [_stop, _cancel, _lose_the_controller])
async def test_restarted_exporter_goes_on_with_the_lease(lab, end_process):
    exporter = lab.exporter(lab.hooks())
    async with create_task_group() as tg:

        async def serve():
            async with create_task_group() as serving:
                tg.start_soon(end, serving.cancel_scope)
                await exporter.serve()

        async def end(serving):
            await lab.controller.status(ExporterStatus.LEASE_READY)
            await end_process(lab, run, serving)

        lab.controller.assign("A")
        async with lab.running(exporter, serve) as run:
            await run.finished()
    assert lab.events() == ["reset", "before A", "close"]
    lab.controller.errors.clear()
    lab.controller.statuses.clear()

    async with lab.started(lab.exporter(lab.hooks())):
        await lab.controller.status(ExporterStatus.LEASE_READY)
        assert lab.events() == []
        lab.controller.end_lease()
        await lab.controller.status(ExporterStatus.AVAILABLE)
        await lab.event("close")
    assert lab.events() == ["after A", "close"]
    assert lab.controller.recorded() == [("before_lease", "SUCCEEDED", 1), ("after_lease", "SUCCEEDED", 1)]


async def test_next_lease_waits_for_the_cleanup_the_last_process_left(lab):
    async with lab.idle(lab.exporter(lab.hooks())) as run:
        lab.controller.assign("A")
        await lab.controller.status(ExporterStatus.LEASE_READY)
        run.exporter.stop(should_unregister=True)
        await run.finished()
    lab.controller.end_lease()
    lab.controller.assign("B")
    async with lab.started(lab.exporter(lab.hooks())):
        await lab.controller.status(ExporterStatus.LEASE_READY)
        assert lab.events() == ["after A", "close", "reset", "before B"]


async def test_setup_that_a_stop_cut_off_runs_again(lab):
    async with lab.idle(lab.exporter(lab.hooks(before=lab.gate("setup")), stop_grace=0.2)) as run:
        lab.controller.assign("A")
        await lab.event("setup waits")
        run.exporter.stop(should_unregister=True)
        await run.finished()
    assert lab.events() == ["reset", "before A", "setup waits", "close"]
    lab.open_gate("setup")
    async with lab.started(lab.exporter(lab.hooks())):
        await lab.controller.status(ExporterStatus.LEASE_READY)
        assert lab.events() == ["reset", "before A"]
        assert lab.controller.recorded() == [("before_lease", "SUCCEEDED", 2)]


async def test_cleanup_that_a_stop_cut_off_runs_again(lab):
    async with lab.idle(lab.exporter(lab.hooks(after=lab.gate("cleanup")), stop_grace=0.2)) as run:
        lab.controller.assign("A")
        await lab.controller.status(ExporterStatus.LEASE_READY)
        lab.controller.end_lease()
        await lab.event("cleanup waits")
        run.exporter.stop(should_unregister=True)
        await run.finished()
    assert lab.controller.owes_cleanup()
    async with lab.idle(lab.exporter(lab.hooks())):
        await lab.event("close")
        assert lab.events() == ["after A", "close"]
        assert lab.controller.recorded()[1:] == [("after_lease", "SUCCEEDED", 2)]


async def test_outcome_of_a_hook_is_recorded_within_the_stop_grace(lab, quick_retries):
    async with lab.idle(lab.exporter(lab.hooks(before=lab.gate("setup")))) as run:
        lab.controller.assign("A")
        await lab.event("setup waits")
        lab.controller.fail("UpdateLeaseHooks", grpc.StatusCode.UNAVAILABLE)
        calls = lab.controller.calls["UpdateLeaseHooks"]
        run.exporter.stop(should_unregister=True)
        lab.open_gate("setup")
        await lab.controller.until(lambda: lab.controller.calls["UpdateLeaseHooks"] > calls + 1)
        lab.controller.recover("UpdateLeaseHooks")
        await run.finished()
    assert lab.controller.recorded() == [("before_lease", "SUCCEEDED", 1)]


async def test_cleanup_that_is_running_finishes_before_a_stop(lab):
    async with lab.idle(lab.exporter(lab.hooks(after=lab.gate("cleanup")))) as run:
        lab.controller.assign("A")
        await lab.controller.status(ExporterStatus.LEASE_READY)
        lab.controller.end_lease()
        await lab.event("cleanup waits")
        run.exporter.stop(should_unregister=True)
        await sleep(0.2)
        assert not run.done.is_set()
        lab.open_gate("cleanup")
        await run.finished()
    assert lab.controller.recorded()[1:] == [("after_lease", "SUCCEEDED", 1)]
    async with lab.idle(lab.exporter(lab.hooks())):
        assert lab.events() == []


@pytest.mark.parametrize(
    ("before", "after", "events", "recorded", "status"),
    [
        pytest.param(
            RUNNING,
            None,
            ["reset", "before A"],
            [("before_lease", "SUCCEEDED", 2)],
            ExporterStatus.LEASE_READY,
            id="setup cut off",
        ),
        pytest.param(
            WARN, None, [], [("before_lease", "FAILED", 1)], ExporterStatus.LEASE_READY, id="setup failed with warn"
        ),
        pytest.param(
            EXIT,
            None,
            [],
            [("before_lease", "FAILED", 1), ("after_lease", "SKIPPED", 1)],
            ExporterStatus.BEFORE_LEASE_HOOK_FAILED,
            id="setup failed with exit",
        ),
        pytest.param(
            SUCCEEDED,
            RUNNING,
            ["after A"],
            [("before_lease", "SUCCEEDED", 1), ("after_lease", "SUCCEEDED", 2)],
            ExporterStatus.AVAILABLE,
            id="cleanup cut off",
        ),
        pytest.param(
            SUCCEEDED,
            SUCCEEDED,
            [],
            [("before_lease", "SUCCEEDED", 1), ("after_lease", "SUCCEEDED", 1)],
            ExporterStatus.AVAILABLE,
            id="cleaned up",
        ),
    ],
)
async def test_restart_during_a_lease(lab, before, after, events, recorded, status):
    lab.controller.assign("A")
    lab.controller.record = jumpstarter_pb2.LeaseHooks(
        lease_name="A", lease_uid="uid-A", client_name="client", before_lease=before, after_lease=after
    )
    async with lab.started(lab.exporter(lab.hooks())) as run:
        await lab.controller.status(status)
        assert lab.controller.messages[-1].startswith(HOOK_WARNING_PREFIX) == (before == WARN)
        await sleep(0.2)
        assert lab.events() == events  # the lease is held, so nothing closes
        assert lab.controller.recorded() == recorded
        assert not run.done.is_set()
    assert lab.controller.released == []


@pytest.mark.parametrize(("before", "after"), [(END_LEASE, None), (SUCCEEDED, END_LEASE)], ids=["setup", "cleanup"])
async def test_restarted_exporter_releases_a_lease_whose_hook_failed_with_end_lease(lab, before, after):
    lab.controller.assign("A")
    lab.controller.record = jumpstarter_pb2.LeaseHooks(
        lease_name="A", lease_uid="uid-A", client_name="client", before_lease=before, after_lease=after
    )
    async with lab.started(lab.exporter(lab.hooks())):
        await lab.controller.until(lambda: lab.controller.released == ["A"])
        await lab.controller.status(ExporterStatus.AVAILABLE)
    assert lab.hooks_run() == []
    assert not lab.controller.owes_cleanup()


@pytest.mark.parametrize(
    ("before", "after", "events", "recorded"),
    [
        pytest.param(
            RUNNING,
            None,
            ["after A", "close"],
            [("before_lease", "FAILED", 1), ("after_lease", "SUCCEEDED", 1)],
            id="setup cut off",
        ),
        pytest.param(
            SUCCEEDED,
            None,
            ["after A", "close"],
            [("before_lease", "SUCCEEDED", 1), ("after_lease", "SUCCEEDED", 1)],
            id="set up",
        ),
        pytest.param(
            SUCCEEDED,
            RUNNING,
            ["after A", "close"],
            [("before_lease", "SUCCEEDED", 1), ("after_lease", "SUCCEEDED", 2)],
            id="cleanup cut off",
        ),
        pytest.param(
            SUCCEEDED,
            SUCCEEDED,
            [],
            [("before_lease", "SUCCEEDED", 1), ("after_lease", "SUCCEEDED", 1)],
            id="cleaned up",
        ),
    ],
)
async def test_lease_that_ended_while_the_exporter_was_down(lab, before, after, events, recorded):
    lab.controller.record = jumpstarter_pb2.LeaseHooks(
        lease_name="A", lease_uid="uid-A", client_name="alice", before_lease=before, after_lease=after
    )
    async with lab.started(lab.exporter(lab.hooks(after=f'echo "$CLIENT_NAME" > {lab.path}/client'))):
        await lab.controller.status(ExporterStatus.AVAILABLE)
        assert not lab.controller.owes_cleanup()
        if events:
            await lab.event("close")
            assert (lab.path / "client").read_text() == "alice\n"
    assert lab.events() == events
    assert lab.controller.recorded() == recorded


async def test_hook_that_must_not_run_twice_fails_after_a_restart(lab):
    lab.controller.assign("A")
    lab.controller.record = jumpstarter_pb2.LeaseHooks(lease_name="A", lease_uid="uid-A", before_lease=RUNNING)
    async with lab.started(lab.exporter(lab.hooks(on_failure="endLease", on_interrupt="fail"))):
        await lab.controller.until(lambda: lab.controller.released == ["A"])
        await lab.controller.status(ExporterStatus.AVAILABLE)
    assert lab.hooks_run() == []
    assert lab.controller.recorded() == [("before_lease", "FAILED", 1), ("after_lease", "SKIPPED", 1)]


async def test_exporter_that_exits_after_its_lease_does_not_leave_it_to_the_next(lab, monkeypatch):
    monkeypatch.setattr("jumpstarter.exporter.exporter.shutdown_runtime_sidecar", lambda: None)
    async with lab.idle(lab.exporter(lab.hooks(), exit_on_lease_end=True)) as run:
        lab.controller.assign("A")
        await lab.controller.status(ExporterStatus.LEASE_READY)
        run.exporter.stop()
        await run.finished()
    assert lab.events() == ["reset", "before A", "after A", "close"]


async def test_hooks_wait_for_the_controller_to_record_them(lab, quick_retries):
    lab.controller.fail("UpdateLeaseHooks", grpc.StatusCode.UNAVAILABLE)
    async with lab.idle(lab.exporter(lab.hooks(before=lab.gate("setup")))):
        lab.controller.assign("A")
        await lab.controller.until(lambda: lab.controller.calls["UpdateLeaseHooks"] > 2)
        assert lab.hooks_run() == []
        lab.controller.recover("UpdateLeaseHooks")
        await lab.event("setup waits")
        lab.controller.fail("UpdateLeaseHooks", grpc.StatusCode.INTERNAL)
        calls = lab.controller.calls["UpdateLeaseHooks"]
        lab.open_gate("setup")
        await lab.controller.until(lambda: lab.controller.calls["UpdateLeaseHooks"] > calls + 2)
        assert "LEASE_READY" not in lab.controller.statuses
        lab.controller.recover("UpdateLeaseHooks")
        await lab.controller.status(ExporterStatus.LEASE_READY)
    assert lab.hooks_run() == ["before A"]


async def test_stop_does_not_wait_for_the_controller_to_record_a_hook(lab, monkeypatch):
    monkeypatch.setattr("jumpstarter.exporter.exporter._RPC_BACKOFF_BASE", TIMEOUT * 2)
    lab.controller.fail("UpdateLeaseHooks", grpc.StatusCode.UNAVAILABLE)
    async with lab.idle(lab.exporter(lab.hooks())) as run:
        lab.controller.assign("A")
        await lab.controller.until(lambda: lab.controller.calls["UpdateLeaseHooks"])
        run.exporter.stop(should_unregister=True)
        await run.finished()
    assert lab.hooks_run() == []


async def test_setup_whose_start_was_recorded_without_a_reply_is_cleaned_up(lab, quick_retries):
    async with lab.idle(lab.exporter(lab.hooks())):
        lab.controller.loses_replies_to = "UpdateLeaseHooks"
        lab.controller.assign("A")
        await lab.controller.until(lambda: lab.controller.recorded())
        lab.controller.end_lease()
        assert lab.controller.owes_cleanup()
        lab.controller.loses_replies_to = None
        await lab.controller.until(lambda: not lab.controller.owes_cleanup())
        lab.controller.assign("B")
        await lab.controller.status(ExporterStatus.LEASE_READY)
    assert "before A" not in lab.events()


async def test_setup_whose_second_start_was_not_recorded_is_cleaned_up(lab, quick_retries):
    lab.controller.assign("A")
    lab.controller.record = jumpstarter_pb2.LeaseHooks(lease_name="A", lease_uid="uid-A", before_lease=RUNNING)
    lab.controller.fail("UpdateLeaseHooks", grpc.StatusCode.UNAVAILABLE)
    async with lab.started(lab.exporter(lab.hooks())):
        await lab.controller.until(lambda: lab.controller.calls["UpdateLeaseHooks"])
        lab.controller.end_lease()
        lab.controller.recover("UpdateLeaseHooks")
        await lab.controller.status(ExporterStatus.AVAILABLE)
    assert lab.hooks_run() == ["after A"]
    assert lab.controller.recorded() == [("before_lease", "FAILED", 1), ("after_lease", "SUCCEEDED", 1)]


async def test_hooks_do_not_run_for_a_lease_the_controller_gave_away(lab):
    async with lab.idle(lab.exporter(lab.hooks())):
        lab.controller.fail("UpdateLeaseHooks", grpc.StatusCode.FAILED_PRECONDITION)
        lab.controller.assign("A")
        await lab.event("close")
        assert lab.hooks_run() == []
        lab.controller.recover("UpdateLeaseHooks")
        lab.controller.assign("B")
        await lab.controller.status(ExporterStatus.LEASE_READY)
    assert lab.hooks_run() == ["before B"]
