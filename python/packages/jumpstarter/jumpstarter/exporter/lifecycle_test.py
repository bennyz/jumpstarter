"""The lifecycle of an exporter and its leases, seen from outside. See the lab in conftest.py."""

import logging

import grpc
import pytest
from anyio import create_task_group, fail_after, sleep
from google.protobuf import empty_pb2
from jumpstarter_protocol import jumpstarter_pb2
from structlog.contextvars import get_contextvars

from jumpstarter.common import HOOK_WARNING_PREFIX, ExporterStatus
from jumpstarter.config.exporter import HookConfigV1Alpha1
from jumpstarter.exporter.conftest import TIMEOUT
from jumpstarter.exporter.hooks import HookExecutor

pytestmark = pytest.mark.anyio

FAIL = "exit 3"
# With records, the lease is kept for the next exporter process instead: see restart_test.py.
without_records = pytest.mark.parametrize("lab", [False], ids=["no-records"], indirect=True)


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


async def test_log_says_what_each_step_was_based_on(lab, caplog):
    caplog.set_level(logging.INFO, logger="jumpstarter.exporter")
    async with lab.idle(lab.exporter(lab.hooks())):
        lab.controller.assign("A")
        await lab.controller.status(ExporterStatus.LEASE_READY)
        lab.controller.end_lease()
        await lab.event("close")
    messages = [record.getMessage() for record in caplog.records]
    steps = [message for message in messages if message.startswith("Lease A: ")]
    assert [step.split(" (")[0] for step in steps] == [
        "Lease A: SET_UP",
        "Lease A: SERVE",
        "Lease A: CLEAN_UP",
        "Lease A: CLOSE",
    ]
    assert "before=SUCCEEDED after=None held=False end_session=False stop=NONE" in steps[2]
    assert messages.index("Input assignment: A (client client) -> None") < messages.index(steps[2])
    changes = [message for message in messages if message.startswith("Input ")]
    assert len(changes) == len(set(changes))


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
            await lab.controller.status(ExporterStatus.OFFLINE)
            async with lab.session() as session:  # its client gets to see the failure first
                await _session_status(session, ExporterStatus.BEFORE_LEASE_HOOK_FAILED)
            lab.controller.dial("late")
            await lab.controller.until(lambda: lab.controller.bridged == ["late"])
            assert not run.done.is_set()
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


@without_records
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


@without_records
async def test_stop_lets_setup_finish_and_cleans_up(lab):
    async with lab.idle(lab.exporter(lab.hooks(before=lab.gate("setup")))) as run:
        lab.controller.assign("A")
        await lab.event("setup waits")
        run.exporter.stop()
        await sleep(0.2)
        assert not run.done.is_set()
        lab.open_gate("setup")
        await run.finished()
    assert lab.events() == ["reset", "before A", "setup waits", "setup goes on", "after A", "close"]


@pytest.mark.parametrize("hook", ["before", "after"])
@pytest.mark.parametrize(
    ("stops", "stop_grace"), [(1, 0.2), (2, TIMEOUT * 2)], ids=["the grace is over", "it is stopped again"]
)
async def test_stopping_exporter_cuts_a_hook_off_once(lab, hook, stops, stop_grace):
    async with lab.idle(lab.exporter(lab.hooks(**{hook: lab.gate(hook)}), stop_grace=stop_grace)) as run:
        lab.controller.assign("A")
        if hook == "after":
            await lab.controller.status(ExporterStatus.LEASE_READY)
            lab.controller.end_lease()
        await lab.event(f"{hook} waits")
        for _ in range(stops):
            run.exporter.stop(should_unregister=True)
        await run.finished()
    lab.open_gate(hook)
    await sleep(0.2)
    assert run.error is None
    assert lab.events()[-2:] == [f"{hook} waits", "close"]
    assert lab.controller.unregistered == 1


async def test_stop_does_not_wait_to_retry_a_release(lab, monkeypatch):
    monkeypatch.setattr("jumpstarter.exporter.exporter._RPC_BACKOFF_BASE", TIMEOUT * 2)
    lab.controller.fail("ReleaseLease", grpc.StatusCode.UNAVAILABLE)
    async with lab.idle(lab.exporter(lab.hooks(before=FAIL, on_failure="endLease"))) as run:
        lab.controller.assign("A")
        await lab.controller.until(lambda: lab.controller.calls["ReleaseLease"])
        run.exporter.stop()
        await run.finished()
    assert lab.events() == ["reset", "before A", "close"]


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


@without_records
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


@without_records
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


@without_records
@pytest.mark.parametrize(
    ("code", "exit_code"), [(grpc.StatusCode.UNAUTHENTICATED, 75), (grpc.StatusCode.INVALID_ARGUMENT, 1)]
)
async def test_rejected_exporter_cleans_up_and_sets_the_exit_code(lab, code, exit_code):
    async with lab.idle(lab.exporter(lab.hooks())) as run:
        lab.controller.assign("A")
        await lab.controller.status(ExporterStatus.LEASE_READY)
        lab.controller.fail("Status", code)
        await run.finished()
    assert run.error is None
    assert run.exporter.exit_code == exit_code
    assert lab.events() == ["reset", "before A", "after A", "close"]


@without_records
async def test_exit_code_of_a_failed_hook_outlasts_the_loss_of_the_controller(lab):
    async with lab.idle(lab.exporter(lab.hooks(before=FAIL, on_failure="exit"))) as run:
        lab.controller.assign("A")
        await lab.controller.status(ExporterStatus.OFFLINE)
        lab.controller.fail("Status", grpc.StatusCode.UNAUTHENTICATED)
        await run.finished()
    assert run.exporter.exit_code == 1


async def test_running_hook_gets_the_stop_grace_when_the_controller_is_lost(lab):
    async with lab.idle(lab.exporter(lab.hooks(before=lab.gate("setup")))) as run:
        lab.controller.assign("A")
        await lab.event("setup waits")
        lab.controller.fail("Status", grpc.StatusCode.UNAUTHENTICATED)
        await sleep(0.5)
        assert not run.done.is_set()
        lab.open_gate("setup")
        await run.finished()
    assert "setup goes on" in lab.events()


async def test_lease_outlives_a_controller_outage(lab):
    async with lab.idle(lab.exporter(lab.hooks(), status_stream_retry_timeout=0.2)) as run:
        lab.controller.assign("A")
        await lab.controller.status(ExporterStatus.LEASE_READY)
        lab.controller.dial("client")
        await lab.controller.until(lambda: lab.controller.bridged)
        lab.controller.fail("Status", grpc.StatusCode.UNAVAILABLE)
        calls = lab.controller.calls["Status"]
        await lab.controller.until(lambda: lab.controller.calls["Status"] > calls + 1)
        await sleep(0.5)
        assert lab.events() == ["reset", "before A"]
        assert lab.controller.disconnected == []
        lab.controller.recover("Status")
        lab.controller.end_lease()
        await lab.event("close")
        assert not run.done.is_set()
    assert lab.events() == ["reset", "before A", "after A", "close"]


async def test_idle_exporter_gives_up_on_a_controller_that_stays_away(lab):
    async with lab.idle(lab.exporter(lab.hooks(), status_stream_retry_timeout=0.2)) as run:
        lab.controller.fail("Status", grpc.StatusCode.UNAVAILABLE)
        await run.finished()
    assert run.error is None
    assert run.exporter.exit_code == 75
    assert lab.controller.unregistered == 0


async def test_status_is_reported_again_after_an_outage(lab):
    async with lab.idle(lab.exporter(lab.hooks())):
        lab.controller.assign("A")
        await lab.controller.status(ExporterStatus.LEASE_READY)
        lab.controller.fail("Status", grpc.StatusCode.UNAVAILABLE)
        calls = lab.controller.calls["Status"]
        await lab.controller.until(lambda: lab.controller.calls["Status"] > calls)
        lab.controller.statuses.clear()
        lab.controller.recover("Status")
        await lab.controller.status(ExporterStatus.LEASE_READY)


async def test_exporter_waits_for_the_controller_to_register(lab, monkeypatch):
    monkeypatch.setattr("jumpstarter.exporter.exporter._RPC_BACKOFF_BASE", 0.02)
    lab.controller.fail("Register", grpc.StatusCode.UNAVAILABLE)
    async with lab.running(lab.exporter(lab.hooks())) as run:
        await lab.controller.until(lambda: lab.controller.calls["Register"] > 2)
        assert not run.done.is_set()
        lab.controller.recover("Register")
        await lab.controller.status(ExporterStatus.AVAILABLE)


async def test_exporter_gives_up_on_a_controller_it_cannot_register_with(lab):
    lab.controller.fail("Register", grpc.StatusCode.UNAVAILABLE)
    async with lab.running(lab.exporter(lab.hooks(), status_stream_retry_timeout=0.2)) as run:
        await run.finished()
    assert run.error is None
    assert run.exporter.exit_code == 75


async def test_stop_ends_the_wait_to_register(lab, monkeypatch):
    monkeypatch.setattr("jumpstarter.exporter.exporter._RPC_BACKOFF_BASE", TIMEOUT * 2)
    lab.controller.fail("Register", grpc.StatusCode.UNAVAILABLE)
    async with lab.running(lab.exporter(lab.hooks())) as run:
        await lab.controller.until(lambda: lab.controller.calls["Register"])
        run.exporter.stop(should_unregister=True)
        await run.finished()
    assert run.error is None
    assert lab.controller.unregistered == 0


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


async def test_exporter_that_exits_after_its_lease_is_not_offered_another(lab, monkeypatch):
    monkeypatch.setattr("jumpstarter.exporter.exporter.shutdown_runtime_sidecar", lambda: None)
    async with lab.idle(lab.exporter(lab.hooks(), exit_on_lease_end=True)) as run:
        reported = len(lab.controller.statuses)
        lab.controller.assign("A")
        await lab.controller.status(ExporterStatus.LEASE_READY)
        async with lab.session() as session:
            await session.EndSession(jumpstarter_pb2.EndSessionRequest())
            await _session_status(session, ExporterStatus.AVAILABLE)  # for the client to see that cleanup is over
        lab.controller.end_lease()
        await run.finished()
    assert "AVAILABLE" not in lab.controller.statuses[reported:]


async def test_logs_of_a_lease_carry_its_context(lab):
    exporter = lab.exporter()
    device_factory, contexts = exporter.device_factory, []

    def device():
        contexts.append(get_contextvars())
        return device_factory()

    exporter.device_factory = device
    async with lab.idle(exporter):
        lab.controller.assign("A", client="ci", build_id="nightly-42", lease_id="not A")
        await lab.controller.status(ExporterStatus.LEASE_READY)
    assert contexts == [
        {"exporter": "lab"},
        {"exporter": "lab", "lease_id": "A", "client": "ci", "build_id": "nightly-42"},
    ]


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


async def test_released_client_is_disconnected_before_cleanup_is_over(lab):
    async with lab.idle(lab.exporter(lab.hooks(after=lab.gate("cleanup")))):
        lab.controller.assign("A")
        lab.controller.dial("client")
        await lab.controller.until(lambda: lab.controller.bridged == ["client"])
        lab.controller.end_lease()
        await lab.event("cleanup waits")
        await lab.controller.until(lambda: lab.controller.disconnected == ["client"])
        lab.open_gate("cleanup")
        await lab.controller.status(ExporterStatus.AVAILABLE)


async def test_client_that_ends_its_session_stays_connected_until_release(lab):
    async with lab.idle(lab.exporter(lab.hooks())):
        lab.controller.assign("A")
        lab.controller.dial("client")
        await lab.controller.until(lambda: lab.controller.bridged == ["client"])
        async with lab.session() as session:
            await session.EndSession(jumpstarter_pb2.EndSessionRequest())
        await lab.controller.status(ExporterStatus.AVAILABLE)
        await sleep(0.2)
        assert lab.controller.disconnected == []
        lab.controller.end_lease()
        await lab.controller.until(lambda: lab.controller.disconnected == ["client"])


async def test_lease_without_a_client_is_not_cleaned_up(lab):
    async with lab.idle(lab.exporter(lab.hooks())):
        lab.controller.assign("A", client="")
        await lab.controller.status(ExporterStatus.LEASE_READY)
        lab.controller.end_lease()
        await lab.controller.status(ExporterStatus.AVAILABLE)
        await lab.event("close")
    assert lab.hooks_run() == ["before A"]


async def test_lease_that_ends_while_its_session_opens_is_not_set_up(lab):
    exporter = lab.exporter(lab.hooks())
    device_factory = exporter.device_factory

    def device():
        exporter.inputs.release()
        return device_factory()

    async with lab.idle(exporter):
        exporter.device_factory = device
        lab.controller.assign("A")
        await lab.event("close")
    assert lab.events() == ["reset", "close"]


async def test_exporter_whose_cleanup_breaks_off_takes_no_other_lease(lab, monkeypatch):
    def no_terminals_left():
        raise OSError("out of pty devices")

    async with lab.idle(lab.exporter(lab.hooks())) as run:
        lab.controller.assign("A")
        await lab.controller.status(ExporterStatus.LEASE_READY)
        monkeypatch.setattr("pty.openpty", no_terminals_left)
        lab.controller.end_lease()
        await lab.controller.status(ExporterStatus.AFTER_LEASE_HOOK_FAILED)
        await lab.event("close")
        monkeypatch.undo()
        lab.controller.assign("B")
        await sleep(0.5)
        assert lab.hooks_run() == ["before A"]
        assert lab.controller.statuses[-1] == "AFTER_LEASE_HOOK_FAILED"
        run.exporter.stop()
        await run.finished()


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


async def test_standalone_exporter_cleans_up_when_the_client_ends_the_session(lab):
    exporter = lab.exporter(lab.hooks())
    async with lab.running(exporter, lambda: exporter.serve_standalone_tcp("127.0.0.1", 0)) as run:
        await lab.event("before standalone")
        async with lab.session() as session:
            await _session_status(session, ExporterStatus.LEASE_READY)
            await session.EndSession(jumpstarter_pb2.EndSessionRequest())
            await _session_status(session, ExporterStatus.AVAILABLE)
        assert lab.events() == ["reset", "before standalone", "after standalone"]
        exporter.stop()
        await run.finished()
    assert lab.events() == ["reset", "before standalone", "after standalone", "close"]


async def test_only_the_configured_hook_runs(lab):
    hooks = HookExecutor(config=HookConfigV1Alpha1(after_lease=lab.hook("after")))
    async with lab.idle(lab.exporter(hooks)):
        lab.controller.assign("A")
        await lab.controller.status(ExporterStatus.LEASE_READY)
        lab.controller.end_lease()
        await lab.event("close")
    assert lab.events() == ["reset", "after A", "close"]
