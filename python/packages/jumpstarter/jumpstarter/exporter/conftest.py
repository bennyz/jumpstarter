"""A lab for exporter lifecycle tests: a controller, a board, and hooks that leave a trace.

Everything the tests see is what the outside world sees: the controller's gRPC API, the
session socket hooks are given, and one log that hooks and the board append to in order.
"""

from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

import grpc
import pytest
from anyio import Event, create_task_group, fail_after, sleep, sleep_forever
from jumpstarter_protocol import jumpstarter_pb2, jumpstarter_pb2_grpc, router_pb2_grpc

from jumpstarter.common import ExporterStatus
from jumpstarter.config.exporter import HookConfigV1Alpha1, HookInstanceConfigV1Alpha1
from jumpstarter.config.tls import TLSConfigV1Alpha1
from jumpstarter.driver import Driver
from jumpstarter.exporter.exporter import Exporter
from jumpstarter.exporter.hooks import HookExecutor

TIMEOUT = 15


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


@dataclass(kw_only=True)
class FakeController(jumpstarter_pb2_grpc.ControllerServiceServicer, router_pb2_grpc.RouterServiceServicer):
    """The controller and router as one exporter sees them."""

    lease: dict | None = None
    statuses: list[str] = field(default_factory=list)
    messages: list[str] = field(default_factory=list)
    released: list[str] = field(default_factory=list)
    bridged: list[str] = field(default_factory=list)
    """Tokens of the client connections the exporter opened to the router."""
    registrations: int = 0
    unregistered: int = 0
    ends_released_leases: bool = True
    errors: dict[str, grpc.StatusCode] = field(default_factory=dict)
    """Status code to fail a method with, by method name."""
    calls: Counter = field(default_factory=Counter)
    _dials: list[str] = field(default_factory=list)
    _changed: Event = field(default_factory=Event)

    def assign(self, name: str, *, uid: str | None = None, client: str = "client", **context: str) -> None:
        self.lease = {"lease_name": name, "lease_uid": uid or f"uid-{name}", "client_name": client, "context": context}
        self.notify()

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
        return jumpstarter_pb2.StatusResponse(leased=self.lease is not None, **(self.lease or {}))

    async def Register(self, request, context):
        await self._enter("Register", context)
        self.registrations += 1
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

    async def Status(self, request, context):
        sent = None
        while True:
            await self._enter("Status", context)
            while (changed := self._changed) and "Status" not in self.errors:
                current = self._status_response()
                if current != sent:
                    sent = current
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
        self.bridged.append(dict(context.invocation_metadata())["authorization"].removeprefix("Bearer "))
        self.notify()
        await sleep_forever()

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
        return self.log.read_text().splitlines() if self.log.exists() else []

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

    def hooks(self, *, before: str = "", after: str = "", on_failure: str = "warn") -> HookExecutor:
        """Both hooks, with a script to run in each."""
        return HookExecutor(
            config=HookConfigV1Alpha1(
                before_lease=self.hook("before", before, on_failure=on_failure),
                after_lease=self.hook("after", after, on_failure=on_failure),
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
        """Run the exporter and forget what registration did to the board."""
        async with self.running(exporter) as run:
            await self.event("close")
            await self.controller.status(ExporterStatus.AVAILABLE)
            self.log.unlink()
            yield run

    @asynccontextmanager
    async def session(self):
        """A client of the session whose hook ran last, through the socket that hook was given."""
        socket = (self.path / "socket").read_text().strip().removeprefix("unix://")
        async with grpc.aio.insecure_channel(f"unix://{socket}") as channel:
            yield jumpstarter_pb2_grpc.ExporterServiceStub(channel)


@pytest.fixture
async def lab(tmp_path, monkeypatch, tls_server_credentials):
    monkeypatch.setenv("JUMPSTARTER_GRPC_INSECURE", "1")
    controller = FakeController()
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
