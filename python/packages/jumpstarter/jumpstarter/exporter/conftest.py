"""A lab for exporter lifecycle tests: a controller, a board, and hooks that leave a trace.

Everything the tests see is what the outside world sees: the controller's gRPC API, the
session socket hooks are given, and one log that hooks and the board append to in order.

The lab also holds every step of every lease against results(), from which lease_steps_test.py
builds the lifetimes it checks. So those cannot be of leases that behave unlike real ones.
"""

from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from uuid import uuid4

import grpc
import pytest
from anyio import Event, create_task_group, fail_after, sleep, sleep_forever
from jumpstarter_protocol import jumpstarter_pb2, jumpstarter_pb2_grpc, router_pb2_grpc

from jumpstarter.common import ExporterStatus, LeaseHookPhase
from jumpstarter.config.exporter import HookConfigV1Alpha1, HookInstanceConfigV1Alpha1
from jumpstarter.config.tls import TLSConfigV1Alpha1
from jumpstarter.driver import Driver
from jumpstarter.exporter.exporter import Exporter
from jumpstarter.exporter.hooks import HookExecutor
from jumpstarter.exporter.lease_steps import (
    Failed,
    Finished,
    HookState,
    LeaseRecord,
    NotSetUp,
    OnFailure,
    Running,
    Skipped,
    Step,
    StopMode,
    Succeeded,
    with_hook,
)
from jumpstarter.exporter.lifecycle import Lifecycle

TIMEOUT = 15

RUNNING = Running()
SKIPPED = Skipped("")
SUCCEEDED = Succeeded()


def failed(on_failure: OnFailure | None) -> Failed:
    return Failed("", on_failure)


OUTCOMES: list[Finished] = [SKIPPED, SUCCEEDED, failed("warn"), failed("endLease"), failed("exit"), failed(None)]


def record_of(before: HookState | None = None, after: HookState | None = None, *, refused: bool = False) -> LeaseRecord:
    record: LeaseRecord = NotSetUp(refused=refused)
    if before is not None:
        record = with_hook(record, "before_lease", before)
    if after is not None:
        record = with_hook(record, "after_lease", after)
    return record


def results(step: Step, record: LeaseRecord, *, resumable: bool, forced: bool) -> list[LeaseRecord]:
    """What the record of a lease can be once a step was performed, or cut off by a forced stop."""
    cut_off = [record] if forced else []
    match step:
        case Step.SET_UP | Step.CLEAN_UP:
            hook = "before_lease" if step is Step.SET_UP else "after_lease"
            if step is Step.CLEAN_UP and record.before_lease == RUNNING:
                record = with_hook(record, "before_lease", failed(None))
            done = [with_hook(record, hook, state) for state in OUTCOMES]
            if resumable:
                done += [replace(with_hook(record, hook, state), refused=True) for state in [RUNNING, *OUTCOMES]]
            if forced:
                cut_off += [record, with_hook(record, hook, RUNNING)]
            return done + cut_off
        case Step.RELEASE:
            return [replace(record, release_requested=True), *cut_off]
        case _:
            return [record]


def outline(record: LeaseRecord) -> LeaseRecord:
    """A record without what next_step does not look at: attempts and messages."""

    def state(hook: HookState | None) -> HookState | None:
        match hook:
            case None:
                return None
            case Failed():
                return failed(hook.on_failure)
            case Skipped():
                return SKIPPED
            case _:
                return replace(hook, attempts=1)

    return replace(record, before_lease=state(record.before_lease), after_lease=state(record.after_lease))


@dataclass(kw_only=True)
class Board(Driver):
    log: Path

    @classmethod
    def client(cls):
        return "jumpstarter.client.DriverClient"

    def _note(self, event: str) -> None:
        with self.log.open("a") as log:
            log.write(event + "\n")

    def reset(self):
        self._note("reset")

    def close(self):
        self._note("close")


def _setup_refusal(record, new, is_assigned: bool) -> str | None:
    if not is_assigned and (not record.HasField("before_lease") or new.phase == LeaseHookPhase.RUNNING):
        return "the lease is not assigned"
    return "cleanup has started" if record.HasField("after_lease") else None


def _cleanup_refusal(record) -> str | None:
    if not record.HasField("before_lease") or record.before_lease.phase == LeaseHookPhase.RUNNING:
        return "setup has not finished"
    return None


def _phase_refusal(old, new) -> str | None:
    if old is None:
        starts = new.phase in (LeaseHookPhase.RUNNING, LeaseHookPhase.SKIPPED)
        return None if starts else "the hook has not started"
    if old == new:
        return None
    if old.phase != LeaseHookPhase.RUNNING:
        return "the hook has finished"
    fits = new.attempts > old.attempts if new.phase == LeaseHookPhase.RUNNING else new.attempts == old.attempts
    return None if fits else f"attempt {old.attempts} is running"


@dataclass(kw_only=True)
class FakeController(jumpstarter_pb2_grpc.ControllerServiceServicer, router_pb2_grpc.RouterServiceServicer):
    """The controller and router as one exporter sees them.

    With keeps_records, it follows the controller's rules for lease hook records
    (applyLeaseHookUpdate in controller_service.go) and for giving out an exporter
    that owes a cleanup (OwesAfterLease).
    """

    keeps_records: bool = False
    lease: dict | None = None
    record: jumpstarter_pb2.LeaseHooks = field(default_factory=jumpstarter_pb2.LeaseHooks)
    loses_replies_to: str | None = None
    """Name of a method that does its work and then fails to answer."""
    statuses: list[str] = field(default_factory=list)
    messages: list[str] = field(default_factory=list)
    released: list[str] = field(default_factory=list)
    bridged: list[str] = field(default_factory=list)
    """Tokens of the client connections the exporter opened to the router."""
    disconnected: list[str] = field(default_factory=list)
    """Those of them that have ended."""
    registrations: int = 0
    unregistered: int = 0
    ends_released_leases: bool = True
    errors: dict[str, grpc.StatusCode] = field(default_factory=dict)
    """Status code to fail a method with, by method name."""
    calls: Counter = field(default_factory=Counter)
    _records_hooks: bool = False
    _waiting: dict | None = None
    _dials: list[str] = field(default_factory=list)
    _changed: Event = field(default_factory=Event)

    def assign(self, name: str, *, uid: str | None = None, client: str = "client", **context: str) -> None:
        lease = {"lease_name": name, "lease_uid": uid or f"uid-{name}", "client_name": client, "context": context}
        is_other = self.lease is None or self.lease["lease_uid"] != lease["lease_uid"]
        if is_other and self.owes_cleanup():
            self.lease, self._waiting = None, lease
        else:
            self.lease = lease
        self.notify()

    def owes_cleanup(self) -> bool:
        """Whether the exporter is kept from new leases until it cleaned up after the last one."""
        after = self.record.after_lease if self.record.HasField("after_lease") else None
        return (
            self._records_hooks
            and self.record.HasField("before_lease")
            and (after is None or after.phase == LeaseHookPhase.RUNNING)
        )

    def recorded(self) -> list[tuple[str, str, int]]:
        """The hooks on record, as (hook, phase, attempts)."""
        return [
            (hook, LeaseHookPhase(state.phase).name, state.attempts)
            for hook in ("before_lease", "after_lease")
            if self.record.HasField(hook) and (state := getattr(self.record, hook))
        ]

    def end_lease(self) -> None:
        self.lease = None
        self.notify()

    def dial(self, token: str) -> None:
        self._dials.append(token)
        self.notify()

    def fail(self, method: str, code: grpc.StatusCode) -> None:
        self.errors[method] = code
        self.notify()

    def recover(self, method: str) -> None:
        del self.errors[method]
        self.notify()

    def notify(self) -> None:
        changed, self._changed = self._changed, Event()
        changed.set()

    async def until(self, condition) -> None:
        with fail_after(TIMEOUT):
            while not condition():
                await self._changed.wait()

    async def status(self, status: ExporterStatus) -> None:
        """Wait until the exporter's latest report is this status."""
        await self.until(lambda: self.statuses and self.statuses[-1] == status.name)

    async def _enter(self, method: str, context) -> None:
        self.calls[method] += 1
        self.notify()
        if method in self.errors:
            await context.abort(self.errors[method], f"{method} fails")

    def _status_response(self) -> jumpstarter_pb2.StatusResponse:
        record = {"lease_hooks": self.record} if self.keeps_records else {}
        return jumpstarter_pb2.StatusResponse(leased=self.lease is not None, **(self.lease or {}), **record)

    async def Register(self, request, context):
        await self._enter("Register", context)
        self.registrations += 1
        self._records_hooks = self.keeps_records and request.records_lease_hooks
        if not self._records_hooks:
            self.record = jumpstarter_pb2.LeaseHooks()
        return jumpstarter_pb2.RegisterResponse(uuid=str(uuid4()))

    async def Unregister(self, request, context):
        await self._enter("Unregister", context)
        self.unregistered += 1
        return jumpstarter_pb2.UnregisterResponse()

    async def GetServiceEndpoints(self, request, context):
        await context.abort(grpc.StatusCode.UNIMPLEMENTED, "no telemetry")

    async def ReportStatus(self, request, context):
        await self._enter("ReportStatus", context)
        self.statuses.append(ExporterStatus.from_proto(request.status).name)
        self.messages.append(request.message)
        self.notify()
        return jumpstarter_pb2.ReportStatusResponse()

    async def ReleaseLease(self, request, context):
        await self._enter("ReleaseLease", context)
        self.released.append(request.name)
        if self.ends_released_leases and self.lease is not None and self.lease["lease_name"] == request.name:
            self.end_lease()
        self.notify()
        return jumpstarter_pb2.ReleaseLeaseResponse()

    async def UpdateLeaseHooks(self, request, context):
        await self._enter("UpdateLeaseHooks", context)
        if not self.keeps_records:
            await context.abort(grpc.StatusCode.UNIMPLEMENTED, "no records")
        if refusal := self._apply(request):
            await context.abort(grpc.StatusCode.FAILED_PRECONDITION, refusal)
        if self._waiting is not None and not self.owes_cleanup():
            self.lease, self._waiting = self._waiting, None
        self.notify()
        if self.loses_replies_to == "UpdateLeaseHooks":
            await context.abort(grpc.StatusCode.UNAVAILABLE, "the reply is lost")
        return self.record

    def _apply(self, request) -> str | None:
        """Take an update into the record, or say why not."""
        hook = request.WhichOneof("hook")
        is_assigned = self.lease is not None and self.lease["lease_uid"] == request.lease_uid
        if self.lease is not None and not is_assigned:
            return "another lease is assigned"
        record = jumpstarter_pb2.LeaseHooks(lease_name=request.lease_name, lease_uid=request.lease_uid)
        if self.record.lease_uid == request.lease_uid:
            record.CopyFrom(self.record)
        elif self.lease is not None:
            record.client_name = self.lease["client_name"]
        new = getattr(request, hook)
        refusal = _setup_refusal(record, new, is_assigned) if hook == "before_lease" else _cleanup_refusal(record)
        refusal = refusal or _phase_refusal(getattr(record, hook) if record.HasField(hook) else None, new)
        if refusal is None:
            getattr(record, hook).CopyFrom(new)
            self.record = record
        return refusal

    async def Status(self, request, context):
        sent = None
        while True:
            await self._enter("Status", context)
            while (changed := self._changed) and "Status" not in self.errors:
                current = self._status_response()
                if current != sent:
                    sent = jumpstarter_pb2.StatusResponse()
                    sent.CopyFrom(current)
                    yield current
                if changed is self._changed:
                    await changed.wait()

    async def Listen(self, request, context):
        await self._enter("Listen", context)
        sent = 0
        while True:
            changed = self._changed
            for token in self._dials[sent:]:
                sent += 1
                yield jumpstarter_pb2.ListenResponse(router_endpoint=self.address, router_token=token)
            if changed is self._changed:
                await changed.wait()

    async def Stream(self, _request_iterator, context):  # ty: ignore[incompatible-method-override]
        token = dict(context.invocation_metadata())["authorization"].removeprefix("Bearer ")
        self.bridged.append(token)
        self.notify()
        try:
            await sleep_forever()
        finally:
            self.disconnected.append(token)
            self.notify()

    address: str = ""


@dataclass(kw_only=True)
class Run:
    """One exporter process."""

    exporter: Exporter
    done: Event = field(default_factory=Event)
    error: BaseException | None = None

    async def finished(self) -> None:
        with fail_after(TIMEOUT):
            await self.done.wait()


@dataclass(kw_only=True)
class Lab:
    controller: FakeController
    path: Path

    @property
    def log(self) -> Path:
        return self.path / "log"

    def events(self) -> list[str]:
        """What happened in this exporter process since it registered, which closes the board once."""
        events = self.log.read_text().splitlines() if self.log.exists() else []
        return events[1:] if events[:1] == ["close"] else events

    def hooks_run(self) -> list[str]:
        return [event for event in self.events() if event.startswith(("before", "after"))]

    async def event(self, *expected: str) -> None:
        """Wait until the log has these events, whatever else it has."""
        with fail_after(TIMEOUT):
            while not all(event in self.events() for event in expected):
                await sleep(0.02)

    def hook(self, name: str, then: str = "", **config) -> HookInstanceConfigV1Alpha1:
        """A hook that logs its name and lease, then runs the script in `then`."""
        script = f'echo "{name} $LEASE_NAME" >> {self.log}\necho "$JUMPSTARTER_HOST" > {self.path}/socket\n{then}'
        return HookInstanceConfigV1Alpha1.model_validate({"script": script, "timeout": TIMEOUT, **config})

    def hooks(self, *, before: str = "", after: str = "", **config) -> HookExecutor:
        """Both hooks, with a script to run in each."""
        return HookExecutor(
            config=HookConfigV1Alpha1(
                before_lease=self.hook("before", before, **config),
                after_lease=self.hook("after", after, **config),
            )
        )

    def gate(self, name: str) -> str:
        """Script that logs that it waits, then waits until `open_gate`, then logs that it goes on."""
        return (
            f"echo '{name} waits' >> {self.log}\n"
            f"while [ ! -e {self.path}/{name}.open ]; do sleep 0.02; done\n"
            f"echo '{name} goes on' >> {self.log}\n"
        )

    def open_gate(self, name: str) -> None:
        (self.path / f"{name}.open").touch()

    def exporter(self, hooks: HookExecutor | None = None, **config) -> Exporter:
        async def channel_factory(token: str) -> grpc.aio.Channel:
            return grpc.aio.insecure_channel(f"unix://{self.path}/controller.sock")

        return Exporter(
            exporter_name="lab",
            channel_factory=channel_factory,
            device_factory=lambda: Board(log=self.log),
            labels={},
            tls=TLSConfigV1Alpha1(insecure=True),
            hook_executor=hooks,
            **config,
        )

    @asynccontextmanager
    async def running(self, exporter: Exporter, serve=None):
        """Run the exporter as `jmp run` does; it is stopped at the end if the test did not stop it."""
        run = Run(exporter=exporter)

        async def process() -> None:
            try:
                async with exporter:
                    await (serve or exporter.serve)()
            except Exception as error:  # noqa: BLE001 - the test decides what to expect
                run.error = error
            finally:
                run.done.set()

        async with create_task_group() as tg:
            tg.start_soon(process)
            try:
                yield run
            finally:
                if not run.done.is_set():
                    exporter.stop()
                    await run.finished()

    @asynccontextmanager
    async def idle(self, exporter: Exporter):
        """Run the exporter and wait until it can take a lease."""
        async with self.started(exporter) as run:
            await self.controller.status(ExporterStatus.AVAILABLE)
            yield run

    @asynccontextmanager
    async def started(self, exporter: Exporter):
        """Run the exporter as a new process, with a log of its own."""
        self.log.unlink(missing_ok=True)
        registrations = self.controller.registrations
        async with self.running(exporter) as run:
            await self.controller.until(lambda: self.controller.registrations > registrations)
            yield run

    @asynccontextmanager
    async def session(self):
        """A client of the session whose hook ran last, through the socket that hook was given."""
        socket = (self.path / "socket").read_text().strip().removeprefix("unix://")
        async with grpc.aio.insecure_channel(f"unix://{socket}") as channel:
            yield jumpstarter_pb2_grpc.ExporterServiceStub(channel)


@pytest.fixture
def surprises(monkeypatch) -> list[str]:
    """What the steps of the test's leases did to their records that results() does not know of."""
    found: list[str] = []
    perform = Lifecycle._perform

    async def observed(self, step, lease, disconnect_clients):
        before = outline(lease.record)
        try:
            await perform(self, step, lease, disconnect_clients)
        finally:
            after, forced = outline(lease.record), self.inputs.latest.stop is StopMode.FORCE
            if after not in results(step, before, resumable=lease.resumable, forced=forced):
                found.append(f"{step.name} turned {before} into {after}")

    monkeypatch.setattr(Lifecycle, "_perform", observed)
    return found


@pytest.fixture(params=[False, True], ids=["no-records", "records"])
async def lab(request, tmp_path, monkeypatch, tls_server_credentials, surprises):
    """A lab with a controller that keeps no hook records, and one that does."""
    monkeypatch.setenv("JUMPSTARTER_GRPC_INSECURE", "1")
    controller = FakeController(keeps_records=request.param)
    server = grpc.aio.server()
    server.add_insecure_port(f"unix://{tmp_path}/controller.sock")
    controller.address = f"127.0.0.1:{server.add_secure_port('127.0.0.1:0', tls_server_credentials)}"
    jumpstarter_pb2_grpc.add_ControllerServiceServicer_to_server(controller, server)
    router_pb2_grpc.add_RouterServiceServicer_to_server(controller, server)
    await server.start()
    try:
        yield Lab(controller=controller, path=tmp_path)
    finally:
        await server.stop(grace=None)
    assert surprises == []
