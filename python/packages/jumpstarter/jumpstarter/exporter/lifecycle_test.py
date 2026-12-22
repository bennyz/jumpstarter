"""The lifecycle of an exporter and its leases, seen from outside. See the lab in conftest.py."""

import grpc
import pytest
from anyio import create_task_group, fail_after, sleep
from google.protobuf import empty_pb2
from jumpstarter_protocol import jumpstarter_pb2

from jumpstarter.common import HOOK_WARNING_PREFIX, ExporterStatus
from jumpstarter.config.exporter import HookConfigV1Alpha1
from jumpstarter.exporter.hooks import HookExecutor

pytestmark = pytest.mark.anyio

FAIL = "exit 3"


async def test_hooks_bracket_a_lease_and_leave_the_exporter_available(lab):
    async with lab.idle(lab.exporter(lab.hooks())) as run:
        lab.controller.assign("A")
        await lab.controller.status(ExporterStatus.LEASE_READY)
        assert lab.events() == ["reset", "before A"]
        lab.controller.end_lease()
        await lab.controller.status(ExporterStatus.AVAILABLE)
        await lab.event("close")
        assert lab.events() == ["reset", "before A", "after A", "close"]
        assert not run.done.is_set()
        lab.controller.assign("B")
        await lab.controller.status(ExporterStatus.LEASE_READY)
    assert lab.controller.released == []


async def test_lease_without_hooks_is_served(lab):
    async with lab.idle(lab.exporter()):
        lab.controller.assign("A")
        await lab.controller.status(ExporterStatus.LEASE_READY)
        lab.controller.end_lease()
        await lab.controller.status(ExporterStatus.AVAILABLE)
    assert lab.events() == ["reset", "close"]


async def test_end_session_cleans_up_once_and_keeps_the_session_until_release(lab):
    async with lab.idle(lab.exporter(lab.hooks())):
        lab.controller.assign("A")
        await lab.controller.status(ExporterStatus.LEASE_READY)
        async with lab.session() as session:
            assert (await session.EndSession(jumpstarter_pb2.EndSessionRequest())).success
            await lab.controller.status(ExporterStatus.AVAILABLE)
            await session.EndSession(jumpstarter_pb2.EndSessionRequest())
            # The lease is still held: the client can read the outcome and the hook's logs.
            status = await session.GetStatus(empty_pb2.Empty())
            assert status.status == ExporterStatus.AVAILABLE.to_proto()
            assert "close" not in lab.events()
        lab.controller.end_lease()
        await lab.event("close")
    assert lab.events() == ["reset", "before A", "after A", "close"]
    assert lab.controller.released == []


async def test_lease_that_ends_during_setup_is_cleaned_up_and_never_ready(lab):
    async with lab.idle(lab.exporter(lab.hooks(before=lab.gate("setup")))):
        lab.controller.assign("A")
        await lab.event("setup waits")
        lab.controller.end_lease()
        await sleep(0.2)
        assert "after A" not in lab.events()
        lab.open_gate("setup")
        await lab.event("close")
    assert lab.events() == ["reset", "before A", "setup waits", "setup goes on", "after A", "close"]
    assert "LEASE_READY" not in lab.controller.statuses


async def test_replacement_lease_waits_for_the_old_one_to_close(lab):
    async with lab.idle(lab.exporter(lab.hooks(after=lab.gate("cleanup")))):
        lab.controller.assign("A")
        await lab.controller.status(ExporterStatus.LEASE_READY)
        lab.controller.assign("B")
        await lab.event("cleanup waits")
        lab.open_gate("cleanup")
        await lab.event("before B")
    order = [event for event in lab.events() if not event.startswith("cleanup")]
    assert order[:6] == ["reset", "before A", "after A", "close", "reset", "before B"]


@pytest.mark.parametrize("policy", ["warn", "endLease", "exit"])
async def test_setup_failure_policy(lab, policy):
    async with lab.idle(lab.exporter(lab.hooks(before=FAIL, on_failure=policy))) as run:
        lab.controller.assign("A")
        if policy == "warn":
            await lab.controller.status(ExporterStatus.LEASE_READY)
            assert lab.controller.messages[-1].startswith(HOOK_WARNING_PREFIX)
            lab.controller.end_lease()
        elif policy == "endLease":
            await lab.controller.until(lambda: lab.controller.released)
        else:
            await lab.event("before A")
            await sleep(0.5)
            assert not run.done.is_set()  # the client gets to see the failure first
            lab.controller.end_lease()
            await run.finished()
        await lab.event("close")
        if policy != "exit":
            await lab.controller.status(ExporterStatus.AVAILABLE)
            assert not run.done.is_set()
    assert lab.hooks_run() == (["before A", "after A"] if policy == "warn" else ["before A"])
    assert lab.controller.released == (["A"] if policy == "endLease" else [])
    assert run.exporter.exit_code == (1 if policy == "exit" else None)
    assert lab.controller.unregistered == (1 if policy == "exit" else 0)


@pytest.mark.parametrize("policy", ["warn", "endLease", "exit"])
async def test_cleanup_failure_policy(lab, policy):
    async with lab.idle(lab.exporter(lab.hooks(after=FAIL, on_failure=policy))) as run:
        lab.controller.assign("A")
        await lab.controller.status(ExporterStatus.LEASE_READY)
        async with lab.session() as session:
            await session.EndSession(jumpstarter_pb2.EndSessionRequest())
        await lab.event("after A")
        if policy == "endLease":
            await lab.controller.until(lambda: lab.controller.released)
        else:
            if policy == "warn":
                await lab.controller.status(ExporterStatus.AVAILABLE)
                assert lab.controller.messages[-1].startswith(HOOK_WARNING_PREFIX)
            lab.controller.end_lease()
        await lab.event("close")
        if policy == "exit":
            await run.finished()
    assert lab.hooks_run() == ["before A", "after A"]
    assert lab.controller.released == (["A"] if policy == "endLease" else [])
    assert run.exporter.exit_code == (1 if policy == "exit" else None)


async def test_lease_still_assigned_after_its_release_is_not_served_again(lab):
    lab.controller.ends_released_leases = False
    async with lab.idle(lab.exporter(lab.hooks(before=FAIL, on_failure="endLease"))):
        lab.controller.assign("A")
        await lab.controller.until(lambda: lab.controller.released)
        lab.controller.assign("A", client="other")
        await sleep(0.5)
        lab.controller.end_lease()
        await lab.controller.status(ExporterStatus.AVAILABLE)
        lab.controller.assign("B")
        await lab.event("before B")
    assert lab.hooks_run()[:2] == ["before A", "before B"]


async def test_stop_cleans_up_the_lease_it_interrupts(lab):
    async with lab.idle(lab.exporter(lab.hooks())) as run:
        lab.controller.assign("A")
        await lab.controller.status(ExporterStatus.LEASE_READY)
        run.exporter.stop(should_unregister=True)
        await run.finished()
    assert run.error is None
    assert lab.events() == ["reset", "before A", "after A", "close"]
    assert lab.controller.unregistered == 1
    assert lab.controller.released == []


async def test_stop_cuts_setup_off_and_cleans_up(lab):
    async with lab.idle(lab.exporter(lab.hooks(before=lab.gate("setup")))) as run:
        lab.controller.assign("A")
        await lab.event("setup waits")
        run.exporter.stop()
        await run.finished()
    assert lab.events() == ["reset", "before A", "setup waits", "after A", "close"]


async def test_drain_serves_the_lease_to_its_end(lab):
    async with lab.idle(lab.exporter(lab.hooks())) as run:
        lab.controller.assign("A")
        await lab.controller.status(ExporterStatus.LEASE_READY)
        run.exporter.stop(wait_for_lease_exit=True, should_unregister=True)
        await sleep(0.3)
        assert lab.events() == ["reset", "before A"]
        lab.controller.end_lease()
        await run.finished()
    assert lab.events() == ["reset", "before A", "after A", "close"]
    assert lab.controller.unregistered == 1


async def test_stop_overrides_a_drain(lab):
    async with lab.idle(lab.exporter(lab.hooks())) as run:
        lab.controller.assign("A")
        await lab.controller.status(ExporterStatus.LEASE_READY)
        run.exporter.stop(wait_for_lease_exit=True)
        run.exporter.stop()
        await run.finished()
    assert lab.events() == ["reset", "before A", "after A", "close"]


async def test_client_sees_the_cleanup_outcome_while_the_exporter_drains(lab):
    async with lab.idle(lab.exporter(lab.hooks())) as run:
        lab.controller.assign("A")
        await lab.controller.status(ExporterStatus.LEASE_READY)
        run.exporter.stop(wait_for_lease_exit=True)
        async with lab.session() as session:
            await session.EndSession(jumpstarter_pb2.EndSessionRequest())
            with fail_after(5):
                await _session_status(session, ExporterStatus.AVAILABLE)
        lab.controller.end_lease()
        await run.finished()
    assert lab.events() == ["reset", "before A", "after A", "close"]


async def test_drain_stops_an_idle_exporter(lab):
    async with lab.idle(lab.exporter(lab.hooks())) as run:
        run.exporter.stop(wait_for_lease_exit=True)
        await run.finished()
    assert lab.events() == []


async def test_cancelled_exporter_still_cleans_up(lab):
    exporter = lab.exporter(lab.hooks())

    async def serve():
        async with create_task_group() as tg:
            tg.start_soon(exporter.serve)
            await lab.event("cancel")
            tg.cancel_scope.cancel()

    async with lab.running(exporter, serve) as run:
        lab.controller.assign("A")
        await lab.controller.status(ExporterStatus.LEASE_READY)
        with lab.log.open("a") as log:
            log.write("cancel\n")
        await run.finished()
    assert lab.events()[-3:] == ["cancel", "after A", "close"]


@pytest.mark.parametrize(
    ("code", "exit_code"), [(grpc.StatusCode.UNAUTHENTICATED, 75), (grpc.StatusCode.INVALID_ARGUMENT, 1)]
)
async def test_terminal_status_error_cleans_up_and_sets_the_exit_code(lab, code, exit_code):
    async with lab.idle(lab.exporter(lab.hooks())) as run:
        lab.controller.assign("A")
        await lab.controller.status(ExporterStatus.LEASE_READY)
        lab.controller.fail("Status", code)
        await run.finished()
    assert run.error is not None
    assert run.exporter.exit_code == exit_code
    assert lab.events() == ["reset", "before A", "after A", "close"]


async def test_lease_outlives_a_short_controller_outage(lab):
    async with lab.idle(lab.exporter(lab.hooks())):
        lab.controller.assign("A")
        await lab.controller.status(ExporterStatus.LEASE_READY)
        lab.controller.fail("Status", grpc.StatusCode.UNAVAILABLE)
        calls = lab.controller.calls["Status"]
        await lab.controller.until(lambda: lab.controller.calls["Status"] > calls + 1)
        assert lab.events() == ["reset", "before A"]
        lab.controller.recover("Status")
        lab.controller.end_lease()
        await lab.event("close")
    assert lab.events() == ["reset", "before A", "after A", "close"]


async def test_exit_on_lease_end_stops_the_runtime_after_cleanup(lab, monkeypatch):
    def shutdown_runtime():
        with lab.log.open("a") as log:
            log.write("runtime stopped\n")

    monkeypatch.setattr("jumpstarter.exporter.exporter.shutdown_runtime_sidecar", shutdown_runtime)
    async with lab.idle(lab.exporter(lab.hooks(), exit_on_lease_end=True)) as run:
        lab.controller.assign("A")
        await lab.controller.status(ExporterStatus.LEASE_READY)
        lab.controller.assign("B")
        await run.finished()
    assert lab.events() == ["reset", "before A", "after A", "close", "runtime stopped"]


async def test_clients_connect_only_once_setup_is_over(lab):
    async with lab.idle(lab.exporter(lab.hooks(before=lab.gate("setup"), after=lab.gate("cleanup")))):
        lab.controller.assign("A")
        lab.controller.dial("early")
        await lab.event("setup waits")
        await sleep(0.3)
        assert lab.controller.bridged == []
        lab.open_gate("setup")
        await lab.controller.until(lambda: lab.controller.bridged == ["early"])
        lab.controller.end_lease()
        await lab.event("cleanup waits")
        lab.open_gate("cleanup")
        await lab.controller.status(ExporterStatus.AVAILABLE)


async def _session_status(session, expected):
    while (await session.GetStatus(empty_pb2.Empty())).status != expected.to_proto():
        await sleep(0.05)


@pytest.mark.parametrize("drain", [True, False])
async def test_standalone_exporter_runs_its_hooks_around_one_session(lab, drain):
    exporter = lab.exporter(lab.hooks())
    async with lab.running(exporter, lambda: exporter.serve_standalone_tcp("127.0.0.1", 0)) as run:
        await lab.event("before standalone")
        async with lab.session() as session:
            await _session_status(session, ExporterStatus.LEASE_READY)
        exporter.stop(wait_for_lease_exit=drain)  # there is no controller to wait for
        await run.finished()
    assert run.error is None
    assert lab.events() == ["reset", "before standalone", "after standalone", "close"]
    assert lab.controller.calls == {}


async def test_only_the_configured_hook_runs(lab):
    hooks = HookExecutor(config=HookConfigV1Alpha1(after_lease=lab.hook("after")))
    async with lab.idle(lab.exporter(hooks)):
        lab.controller.assign("A")
        await lab.controller.status(ExporterStatus.LEASE_READY)
        lab.controller.end_lease()
        await lab.event("close")
    assert lab.events() == ["reset", "after A", "close"]
