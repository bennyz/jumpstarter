import inspect
import logging
import math
import os
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING, Any, Self

import anyio
import grpc
from anyio import (
    TASK_STATUS_IGNORED,
    AsyncContextManagerMixin,
    CancelScope,
    Event,
    connect_unix,
    create_memory_object_stream,
    create_task_group,
    move_on_after,
    sleep,
    to_thread,
)
from anyio.abc import TaskGroup, TaskStatus
from google.protobuf import empty_pb2
from jumpstarter_protocol import (
    jumpstarter_pb2,
    jumpstarter_pb2_grpc,
    telemetry_pb2_grpc,
)

from jumpstarter.common import ExporterStatus, Metadata, TemporarySocket
from jumpstarter.common.exceptions import CertificateDiscoveryError
from jumpstarter.common.streams import connect_router_stream
from jumpstarter.common.telemetry_token import TelemetryCredential
from jumpstarter.config.env import JMP_GRPC_INSECURE, JUMPSTARTER_GRPC_INSECURE
from jumpstarter.config.exporter import (
    DEFAULT_STATUS_STREAM_RETRY_TIMEOUT,
    DEFAULT_STOP_GRACE,
    HookInstanceConfigV1Alpha1,
)
from jumpstarter.config.tls import TLSConfigV1Alpha1
from jumpstarter.exporter.hook_record import update_request
from jumpstarter.exporter.hooks import HookExecutor
from jumpstarter.exporter.inputs import InputBuffer, Inputs, LeaseKey
from jumpstarter.exporter.lease_context import LeaseContext
from jumpstarter.exporter.lease_steps import HOOK_NAMES, HookState, HookType, Running, StopMode
from jumpstarter.exporter.lifecycle import DisconnectClients, Lifecycle, OpenSession
from jumpstarter.exporter.metrics_stream import MetricsStreamClient
from jumpstarter.exporter.session import Session
from jumpstarter.exporter.telemetry import TelemetryLogHandler
from jumpstarter.exporter.token_refresh import (
    calculate_token_refresh_sleep,
    calculate_token_rotation_retry_sleep,
    is_internal_exporter_token,
)
from jumpstarter.logging import clear_log_context, set_log_context

if TYPE_CHECKING:
    from jumpstarter.driver import Driver

logger = logging.getLogger(__name__)

# gRPC retry configuration
# Worst case ~18 min (21 attempts × 30s timeout + backoff sum ~8 min).
# The exporter has nothing useful to do while the controller is unreachable —
# a restarted one would only wait in _register_with_controller.
_TRANSIENT_GRPC_CODES = frozenset({grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.DEADLINE_EXCEEDED})
_RPC_MAX_RETRIES = 20
_RPC_BACKOFF_BASE = 1.0
_RPC_BACKOFF_CAP = 30.0
_RPC_TIMEOUT = 30
_TOKEN_REFRESH_CHECK_INTERVAL = 3600.0
_TOKEN_ROTATION_RETRY_INTERVAL = 3600.0
_FAIL_FAST_CODES = frozenset({
    grpc.StatusCode.UNAUTHENTICATED,
    grpc.StatusCode.PERMISSION_DENIED,
    grpc.StatusCode.NOT_FOUND,
    grpc.StatusCode.INVALID_ARGUMENT,
    grpc.StatusCode.UNIMPLEMENTED,
})
_RESTARTABLE_STREAM_CODES = frozenset({
    grpc.StatusCode.UNAUTHENTICATED,
    grpc.StatusCode.PERMISSION_DENIED,
})
_TEMPORARY_STREAM_FAILURE_EXIT_CODE = 75  # EX_TEMPFAIL; service managers may restart this.
_RECORD_REFUSED_CODES = frozenset({grpc.StatusCode.FAILED_PRECONDITION, grpc.StatusCode.INVALID_ARGUMENT})


def _rpc_backoff(attempt: int) -> float:
    # The exponent is clamped so unbounded retry loops cannot overflow.
    return min(_RPC_BACKOFF_BASE * 2 ** min(attempt, 10), _RPC_BACKOFF_CAP)


_SEVERITY_MAP = {
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "warning": logging.WARNING,
    "error": logging.ERROR,
    "critical": logging.CRITICAL,
}


def _severity_to_level(severity: str) -> int:
    """Map a JEP-0013 severity string to a Python logging level."""
    key = severity.lower() if severity else ""
    level = _SEVERITY_MAP.get(key)
    if level is None:
        if key:
            import structlog
            structlog.get_logger(__name__).warning(
                "Unrecognized min_severity value, defaulting to info",
                value=severity,
                accepted=list(_SEVERITY_MAP),
            )
        return logging.INFO
    return level


# Sidecar launcher socket injected by the ExporterSet QEMU provisioner.
_LAUNCHER_SOCKET_ENV = "JUMPSTARTER_LAUNCHER_SOCKET"
_DEFAULT_JMP_EXEC = "/shared/jumpstarter-exec"


def shutdown_runtime_sidecar(
    *,
    socket_path: str | None = None,
    binary: str | None = None,
    timeout: float = 10.0,
) -> bool:
    """Ask jumpstarter-exec serve (runtime container PID 1) to exit cleanly.

    With native sidecars (KEP-753), kubelet already terminates ``target-runtime``
    after the exporter (main) container exits, so Pod completion does not depend
    on this call. Invoking ``jumpstarter-exec shutdown`` is best-effort: it
    SIGTERMs in-flight Exec children (e.g. QEMU) for a faster, cleaner teardown
    than waiting for the Pod termination grace period.

    Returns True if a shutdown was attempted successfully, False if no launcher
    socket is configured (non-sidecar / InPlaceReuse hosts) or shutdown failed.

    Callers on the async event loop must offload this via
    ``await to_thread.run_sync(shutdown_runtime_sidecar)``.
    """
    import os
    import subprocess
    from pathlib import Path

    sock = socket_path or os.environ.get(_LAUNCHER_SOCKET_ENV)
    if not sock:
        return False

    exec_bin = Path(binary) if binary else Path(_DEFAULT_JMP_EXEC)
    if not exec_bin.is_file():
        # Fall back to the binary next to the socket (same shared volume).
        candidate = Path(sock).parent / "jumpstarter-exec"
        if candidate.is_file():
            exec_bin = candidate
        else:
            logger.warning(
                "jumpstarter-exec binary not found at %s or %s; cannot shut down runtime",
                _DEFAULT_JMP_EXEC,
                candidate,
            )
            return False

    cmd = [str(exec_bin), "shutdown", "--socket", sock]
    logger.info("Shutting down runtime sidecar via %s", " ".join(cmd))
    try:
        result = subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=timeout)
    except OSError as e:
        # FileNotFoundError, PermissionError, and other pre-exec failures.
        logger.warning("jumpstarter-exec not executable at %s: %s", exec_bin, e)
        return False
    except subprocess.TimeoutExpired:
        logger.warning("jumpstarter-exec shutdown timed out after %ss", timeout)
        return False

    if result.returncode != 0:
        logger.warning(
            "jumpstarter-exec shutdown exited %s: stdout=%r stderr=%r",
            result.returncode,
            result.stdout,
            result.stderr,
        )
        return False

    logger.info("Runtime sidecar shutdown acknowledged")
    return True


@dataclass(kw_only=True)
class Exporter(AsyncContextManagerMixin, Metadata):
    """Represents a Jumpstarter Exporter runtime instance.

    Inherits from Metadata, which provides:
        uuid: Unique identifier for the exporter instance (UUID4)
        labels: Key-value labels for exporter identification and selector matching
    """

    # Public Configuration Fields

    # JWT subject for this exporter. Register no longer carries
    # jumpstarter.dev/name (#1058), so the name is not stored in labels.
    exporter_name: str = "unknown"

    channel_factory: Callable[[str], Awaitable[grpc.aio.Channel]]
    """Factory function for creating gRPC channels to communicate with the controller.

    Called multiple times throughout the exporter lifecycle to establish connections.
    Receives the current token and handles authentication, credentials, and channel configuration.
    Used when creating controller stubs, unregistering, and establishing streams.
    """

    device_factory: Callable[[], "Driver"]
    """Factory function for creating Driver instances representing the hardware/devices.

    Called when creating Sessions to provide access to the underlying device.
    The Driver can contain child drivers in a composite pattern, representing
    the full device tree being exported. Typically created from ExporterConfigV1Alpha1.
    """

    tls: TLSConfigV1Alpha1 = field(default_factory=TLSConfigV1Alpha1)
    """TLS/SSL configuration for secure communication with router and controller.

    Contains certificate authority (ca) and insecure flag for certificate verification.
    Passed to connect_router_stream() when handling client connections.
    Default creates empty config with ca="" and insecure=False.
    """

    grpc_options: dict[str, str] = field(default_factory=dict)
    """Custom gRPC channel options that override or supplement default settings.

    Merged with defaults (round_robin load balancing, keepalive settings, etc.).
    Configured via YAML as grpcOptions in exporter config.
    Passed to connect_router_stream() for client connections.
    """

    motd: str | None = field(default=None)
    """Message of the day shown to clients when they enter a shell on this exporter.

    Configured via YAML as motd in exporter config and returned to clients in GetReport.
    """

    hook_executor: HookExecutor | None = field(default=None)
    """Optional executor for lifecycle hooks (before-lease and after-lease).

    When configured, runs custom scripts at key points in the lease lifecycle:
    - before-lease: Runs when transitioning to leased state (setup, validation)
    - after-lease: Runs when transitioning from leased state (cleanup, reset)
    Created when hooks.before_lease or hooks.after_lease are defined in config.
    """

    exit_on_lease_end: bool = field(default=False)
    """When True, the exporter exits after serving one lease."""

    status_stream_retry_timeout: float = DEFAULT_STATUS_STREAM_RETRY_TIMEOUT
    """Maximum seconds without the controller: to register, or for a Status item while no lease is served."""

    stop_grace: float = DEFAULT_STOP_GRACE
    """Seconds that what is running may go on once the exporter is to stop without waiting for its lease."""

    token: str = field(default="")
    """Bearer token used to authenticate with the telemetry service.

    Set from ExporterConfigV1Alpha1.token so PushLogs calls can include
    the exporter's JWT as an Authorization header.
    """

    on_token_rotated: Callable[[str], Awaitable[None] | None] | None = field(default=None)
    """Optional callback invoked when the authentication token is rotated.

    Passed the new token string. Can be async or sync.
    """

    _token_rotation_unsupported: bool = field(init=False, default=False)

    # Internal State Fields

    _registered: bool = field(init=False, default=False)
    """Tracks whether exporter has successfully registered with the controller.

    Set to True after successful registration. Used to determine if unregistration
    is needed during cleanup.
    """

    _unregister: bool = field(init=False, default=False)
    """Internal flag indicating whether to actively unregister during shutdown.

    Set when stop(should_unregister=True) is called. When False, relies on
    heartbeat timeout for implicit unregistration.
    """

    inputs: InputBuffer = field(init=False, default_factory=InputBuffer)
    """The lease, EndSession and stop requests the lifecycle acts on."""

    _lease_context: LeaseContext | None = field(init=False, default=None)
    """The lease whose session is open."""

    _tg: TaskGroup | None = field(init=False, default=None)
    """Reference to the anyio TaskGroup managing concurrent tasks.

    Manages streams and connection handling tasks, which run beside the lifecycle.
    Set during serve() and cleared when done.
    """

    _exporter_status: ExporterStatus = field(init=False, default=ExporterStatus.OFFLINE)
    """Current status of the exporter.

    Updated via report_status() and reported to controller and session.
    Possible values: OFFLINE, AVAILABLE, BEFORE_LEASE_HOOK, LEASE_READY,
    AFTER_LEASE_HOOK, BEFORE_LEASE_HOOK_FAILED, AFTER_LEASE_HOOK_FAILED.
    """

    _exit_code: int | None = field(init=False, default=None)
    """Exit code to use when the exporter shuts down.

    Hook failures with on_failure='exit' use 1 to request shutdown. A Status
    outage or an authentication/authorization error uses 75 to request a
    service-manager restart, unless a hook failure came first.
    """

    _controller_stream_failed: bool = field(init=False, default=False)
    """Skip controller RPCs during cleanup after a fatal stream failure."""

    _standalone: bool = field(init=False, default=False)
    """When True, exporter runs without a controller (TCP listener only).

    report_status and __aexit__ skip controller calls when _standalone is True.
    """

    _telemetry_handler: "TelemetryLogHandler | None" = field(init=False, default=None)
    """Optional telemetry log handler that pushes log entries to jumpstarter-telemetry.

    Created after successful registration when GetServiceEndpoints returns a
    telemetry endpoint. None when telemetry is not configured or not available.
    """

    _telemetry_channel: grpc.aio.Channel | None = field(init=False, default=None)
    """gRPC channel to the telemetry service. Closed on exporter shutdown."""

    _metrics_stream: MetricsStreamClient | None = field(init=False, default=None)
    """Optional MetricsStream client. Started next to the log flush loop when telemetry is configured."""

    _telemetry_credential: TelemetryCredential | None = field(init=False, default=None)
    """Token sent on telemetry calls. Renewed next to the log flush loop."""

    _status_drain_active: bool = field(init=False, default=False)
    """True only while serve()'s task group is running and the drain task is active.

    When True, report_status enqueues status updates for background processing.
    When False (registration, unregistration), report_status awaits directly.
    """

    _pending_status_request: jumpstarter_pb2.ReportStatusRequest | None = field(init=False, default=None)
    """Latest status update pending delivery by the background drain task.

    "Latest wins" semantics: if multiple report_status calls happen while the
    drain task is busy retrying, only the most recent one is sent.
    """

    _status_rpc_event: Event = field(init=False, default_factory=Event)
    """Signals the drain task that a new status update is pending."""

    @property
    def name(self) -> str:
        return self.exporter_name

    @property
    def status(self) -> ExporterStatus:
        """The status last reported."""
        return self._exporter_status

    @property
    def records_lease_hooks(self) -> bool:
        """Whether the controller is to keep a record of hooks, for the next exporter process to go on from.

        Not with exit_on_lease_end: the runtime the lease uses goes away with the process.
        """
        return self.hook_executor is not None and not self.exit_on_lease_end

    @property
    def standalone(self) -> bool:
        """Whether it runs without a controller, and serves the one client that connects over TCP."""
        return self._standalone

    def hook_config(self, hook: HookType) -> HookInstanceConfigV1Alpha1 | None:
        return getattr(self.hook_executor.config, hook) if self.hook_executor is not None else None

    def stop(self, wait_for_lease_exit=False, should_unregister=False, exit_code: int | None = None):
        """Signal the exporter to stop. A lease it serves is cleaned up first, or left to the next process.

        What is running gets stop_grace seconds to end. A second request to stop
        without waiting for the lease cuts it off.

        Args:
            wait_for_lease_exit (bool): If True, wait for the current lease to
            exit before stopping. If no lease is active, stops immediately.
            should_unregister (bool): If True, unregister from controller. Otherwise rely on heartbeat.
            exit_code (int | None): If set, the exporter will exit with this code.
        """
        if exit_code is not None:
            self._exit_code = exit_code
        self._unregister = should_unregister
        if wait_for_lease_exit:
            # A standalone exporter has no controller that could end its lease.
            mode = StopMode.NOW if self._standalone else StopMode.DRAIN
        else:
            mode = StopMode.FORCE if self.inputs.latest.stopping else StopMode.NOW
        logger.info("Stopping exporter (%s, unregister=%s)", mode.name, should_unregister)
        self.inputs.request_stop(mode)

    def drain(self) -> None:
        """Take no other lease, and stop once the one being served has ended."""
        self._unregister = True
        self.inputs.request_stop(StopMode.DRAIN)

    @property
    def exit_code(self) -> int | None:
        """Get the exit code for the exporter.

        Returns:
            The requested exit code, or None if no explicit code was set.
        """
        return self._exit_code

    @asynccontextmanager
    async def _controller_stub(self) -> AsyncGenerator[jumpstarter_pb2_grpc.ControllerServiceStub, None]:
        """Create a controller service stub as a context manager.

        Yields:
            ControllerServiceStub connected to the controller

        The underlying channel is automatically closed when the context exits.
        """
        channel = await self.channel_factory(self.token)
        try:
            yield jumpstarter_pb2_grpc.ControllerServiceStub(channel)
        finally:
            await channel.close()

    async def _retry_stream(
        self,
        stream_name: str,
        stream_factory: Callable[[jumpstarter_pb2_grpc.ControllerServiceStub], AsyncGenerator],
        send_tx,
        backoff: float = 0.5,
        outage_budget: float = math.inf,
        on_reconnect: Callable[[], None] = lambda: None,
    ):
        """Reconnect a controller stream until data resumes.

        Gives up on a controller that rejects the exporter, or that is away for longer than
        the outage budget while no lease is served. The clients of a lease are connected
        through the router, so the lease goes on for as long as an outage takes.
        """
        delay = backoff
        outage_started: float | None = None
        while True:
            scope = CancelScope(deadline=self._outage_deadline(outage_started, outage_budget))
            try:
                with scope:
                    async with self._controller_stub() as controller:
                        async for item in stream_factory(controller):
                            if outage_started is not None:
                                logger.info(
                                    "%s stream reconnected after %.1fs",
                                    stream_name,
                                    anyio.current_time() - outage_started,
                                )
                                outage_started = None
                                scope.deadline = math.inf
                                on_reconnect()
                            delay = backoff
                            await send_tx.send(item)
            except (grpc.aio.AioRpcError, CertificateDiscoveryError, OSError) as e:
                if isinstance(e, grpc.aio.AioRpcError) and e.code() in _FAIL_FAST_CODES:
                    # A new process reloads rotated credentials; PermissionDenied
                    # can also mean the controller temporarily lost API access.
                    exit_code = _TEMPORARY_STREAM_FAILURE_EXIT_CODE if e.code() in _RESTARTABLE_STREAM_CODES else 1
                    message = f"{stream_name} stream failed: {e.code().name}: {e.details()}"
                    self._give_up_on_controller(message, exit_code)
                    return
                reason = str(e)
            else:
                reason = "stream ended" if not scope.cancelled_caught else "outage deadline reached"

            now = anyio.current_time()
            if outage_started is None:
                outage_started = now
                logger.warning("%s stream interrupted (%s); retrying", stream_name, reason)
            else:
                logger.debug("%s stream still unavailable: %s", stream_name, reason)

            deadline = self._outage_deadline(outage_started, outage_budget)
            if now >= deadline:
                message = f"{stream_name} stream unavailable for {now - outage_started:.1f}s"
                self._give_up_on_controller(message, _TEMPORARY_STREAM_FAILURE_EXIT_CODE)
                return
            # Keep the lease session alive until Status confirms release. EOF
            # needs the same backoff as an error to avoid a busy reconnect loop.
            await sleep(min(delay, deadline - now))
            delay = min(delay * 2, 5.0)

    def _outage_deadline(self, outage_started: float | None, budget: float) -> float:
        if outage_started is None or self._lease_context is not None:
            return math.inf
        return outage_started + budget

    def _give_up_on_controller(self, reason: str, exit_code: int) -> None:
        logger.error("%s; stopping", reason)
        self._controller_stream_failed = True
        if self._exit_code is None:
            self._exit_code = exit_code
        self.inputs.request_stop(StopMode.NOW)

    def _listen_stream_factory(
        self, lease_name: str
    ) -> Callable[[jumpstarter_pb2_grpc.ControllerServiceStub], AsyncGenerator[jumpstarter_pb2.ListenResponse, None]]:
        """Create a stream factory for listening to connection requests."""

        def factory(
            ctrl: jumpstarter_pb2_grpc.ControllerServiceStub,
        ) -> AsyncGenerator[jumpstarter_pb2.ListenResponse, None]:
            return ctrl.Listen(jumpstarter_pb2.ListenRequest(lease_name=lease_name))

        return factory

    def _status_stream_factory(
        self,
    ) -> Callable[[jumpstarter_pb2_grpc.ControllerServiceStub], AsyncGenerator[jumpstarter_pb2.StatusResponse, None]]:
        """Create a stream factory for status updates."""

        def factory(
            ctrl: jumpstarter_pb2_grpc.ControllerServiceStub,
        ) -> AsyncGenerator[jumpstarter_pb2.StatusResponse, None]:
            return ctrl.Status(jumpstarter_pb2.StatusRequest())

        return factory

    async def _register_with_controller(self, local_channel: grpc.aio.Channel):
        """Register the exporter with the controller, unless it is told to stop before that is possible.

        Args:
            local_channel: The local Unix socket channel to get device reports from
        """
        # Get device reports from the local session
        exporter_stub = jumpstarter_pb2_grpc.ExporterServiceStub(local_channel)
        response: jumpstarter_pb2.GetReportResponse = await exporter_stub.GetReport(empty_pb2.Empty())

        # Register with the REMOTE controller (not the local session)
        logger.info("Registering exporter with controller")
        request = jumpstarter_pb2.RegisterRequest(
            labels=self.labels,
            reports=response.reports,
            records_lease_hooks=self.records_lease_hooks,
        )
        async with self.inputs.cancel_when(lambda inputs: inputs.stop is not StopMode.NONE):
            with move_on_after(self.status_stream_retry_timeout):
                await self._register(request)
                self._registered = True
            if not self._registered:
                message = f"Could not register for {self.status_stream_retry_timeout:g}s"
                self._give_up_on_controller(message, _TEMPORARY_STREAM_FAILURE_EXIT_CODE)
        if not self._registered:
            return

        # Discover optional telemetry service endpoint.
        await self._setup_telemetry()

    async def _register(self, request: jumpstarter_pb2.RegisterRequest) -> None:
        """Register, trying again for as long as the controller cannot be reached."""
        attempt = 0
        while True:
            try:
                async with self._controller_stub() as controller:
                    await controller.Register(request)
                return
            except (grpc.aio.AioRpcError, CertificateDiscoveryError, OSError) as error:
                if isinstance(error, grpc.aio.AioRpcError) and error.code() in _FAIL_FAST_CODES:
                    raise
                logger.warning("Could not register, attempt %d: %s", attempt + 1, error)
            await sleep(_rpc_backoff(attempt))
            attempt += 1

    async def _setup_telemetry(self) -> None:
        """Discover and connect to the optional telemetry service.

        Calls GetServiceEndpoints on the controller. When a telemetry endpoint is
        returned, a gRPC channel is created, TelemetryLogHandler is attached
        to the root Python logger, and a MetricsStreamClient is prepared for
        reverse-scrape. Safe to call multiple times; subsequent calls
        are no-ops if a handler is already configured.
        """
        if self._telemetry_handler is not None:
            return

        try:
            resp = await self._get_service_endpoints()
        except grpc.aio.AioRpcError as e:
            # Older controllers that don't support this RPC return UNIMPLEMENTED.
            # Any other error is also non-fatal — telemetry is best-effort.
            logger.debug("GetServiceEndpoints unavailable: %s", e.code())
            return

        if not resp.telemetry_endpoints:
            logger.debug("No telemetry endpoint configured, skipping telemetry setup")
            return

        ep = resp.telemetry_endpoints[0]
        logger.info("Connecting to telemetry service at %s (min_severity=%s)", ep.endpoint, ep.min_severity)

        grpc_insecure = (
            self.tls.insecure
            or os.getenv(JMP_GRPC_INSECURE) == "1"
            or os.getenv(JUMPSTARTER_GRPC_INSECURE) == "1"
        )

        if ep.certificate:
            # Use CA certificate provided by the controller for the telemetry endpoint.
            self._telemetry_channel = grpc.aio.secure_channel(
                ep.endpoint,
                grpc.ssl_channel_credentials(root_certificates=ep.certificate.encode()),
            )
        elif grpc_insecure:
            # Development/testing mode: plaintext gRPC, no TLS at all.
            self._telemetry_channel = grpc.aio.insecure_channel(ep.endpoint)
        else:
            # Production: TLS with system CA pool.
            self._telemetry_channel = grpc.aio.secure_channel(
                ep.endpoint, grpc.ssl_channel_credentials()
            )
        stub = telemetry_pb2_grpc.TelemetryServiceStub(self._telemetry_channel)
        # Both consumers read the token per request, so renewal reaches them.
        credential = TelemetryCredential(ep)
        self._telemetry_credential = credential
        handler = TelemetryLogHandler(stub, namespace=getattr(self, "namespace", "") or "", token=credential)
        handler.setLevel(_severity_to_level(ep.min_severity))
        logging.getLogger().addHandler(handler)
        self._telemetry_handler = handler
        self._metrics_stream = MetricsStreamClient(
            stub,
            # JWT subject. Not the jumpstarter.dev/name label (#1058).
            identity=self.exporter_name,
            token=credential,
        )
        logger.info("Telemetry log handler attached")

    async def _get_service_endpoints(self) -> jumpstarter_pb2.GetServiceEndpointsResponse:
        async with self._controller_stub() as controller:
            return await controller.GetServiceEndpoints(
                jumpstarter_pb2.GetServiceEndpointsRequest(),
                timeout=_RPC_TIMEOUT,
            )

    async def rotate_token(self) -> str:
        """Request a newly signed authentication token from the controller.

        Updates self.token and invokes the on_token_rotated callback if configured.

        Returns:
            The newly rotated token string.
        """
        async with self._controller_stub() as controller:
            response: jumpstarter_pb2.RotateTokenResponse = await controller.RotateToken(
                jumpstarter_pb2.RotateTokenRequest(),
                timeout=_RPC_TIMEOUT,
            )

        new_token = response.token
        self.token = new_token

        if self.on_token_rotated is not None:
            try:
                res = self.on_token_rotated(new_token)
                if inspect.isawaitable(res):
                    await res
            except Exception:
                logger.exception("Error in on_token_rotated callback")

        return new_token

    async def _token_refresh_loop(self) -> None:
        """Monitor token expiration and request a new token when it is about to expire."""
        while True:
            # The server also verifies the internal signature, issuer and exporter UID.
            if not is_internal_exporter_token(self.token):
                logger.debug("Token is not an internal exporter credential; automatic refresh disabled")
                return
            sleep_duration = calculate_token_refresh_sleep(self.token)
            if sleep_duration is None:
                logger.debug("Token does not have an expiry claim; automatic refresh disabled")
                return

            if sleep_duration > 0:
                logger.debug("Token refresh scheduled in %.1f seconds", sleep_duration)
                await sleep(min(sleep_duration, _TOKEN_REFRESH_CHECK_INTERVAL))
                continue

            if not await self._rotate_token_with_retry():
                return

    async def _rotate_token_with_retry(self) -> bool:
        attempt = 0
        while True:
            # The controller rejects an expired token before it reaches rotation.
            if calculate_token_rotation_retry_sleep(self.token, _TOKEN_ROTATION_RETRY_INTERVAL) <= 0:
                logger.error("Exporter token expired; re-provision the exporter credential")
                return False
            try:
                logger.info("Token is about to expire; requesting new token from controller")
                await self.rotate_token()
                self._token_rotation_unsupported = False
                logger.info("Successfully refreshed exporter authentication token")
                return True
            except grpc.aio.AioRpcError as e:
                code = e.code()
                if code == grpc.StatusCode.UNAUTHENTICATED:
                    # The controller rejected the credential itself (expired by its clock,
                    # or from an issuer it does not trust), so renewal cannot succeed.
                    logger.error("Failed to rotate token (%s): %s", code, e.details())
                    return False
                if code in (grpc.StatusCode.UNIMPLEMENTED, grpc.StatusCode.PERMISSION_DENIED):
                    delay = calculate_token_rotation_retry_sleep(self.token, _TOKEN_ROTATION_RETRY_INTERVAL)
                    if delay <= 0:
                        continue  # reported as expired at the top of the loop
                    if code == grpc.StatusCode.UNIMPLEMENTED:
                        log = logger.debug if self._token_rotation_unsupported else logger.warning
                        log("Controller does not support token rotation (UNIMPLEMENTED); retrying in %.1fs", delay)
                        self._token_rotation_unsupported = True
                    else:
                        logger.warning("Token rotation denied (%s); retrying in %.1fs", e.details(), delay)
                    await sleep(delay)
                    return True
                failure = f"{code}: {e.details()}"
            except Exception as e:  # noqa: BLE001 - keep retrying after unexpected refresh failures
                failure = str(e)
            backoff = _rpc_backoff(attempt)
            attempt += 1
            logger.warning("Failed to rotate token (%s); retrying in %.1fs (attempt %d)", failure, backoff, attempt)
            await sleep(backoff)

    async def _retry_rpc(
        self,
        rpc_call: Callable,
        description: str,
        *,
        non_retryable_codes: frozenset[grpc.StatusCode] = frozenset(),
        wanted: Callable[[], bool] = lambda: True,
    ) -> tuple[bool, grpc.StatusCode | None]:
        """Retry a unary gRPC call with exponential backoff.

        Args:
            rpc_call: Async callable that takes a controller stub and performs the RPC
            description: Human-readable description for log messages
            non_retryable_codes: gRPC status codes that should cause immediate return
                without retry (e.g. UNIMPLEMENTED for unsupported RPCs)
            wanted: Checked before every send; the call is dropped once it returns False

        Returns:
            (True, None) on success.
            (False, status_code) on non-retryable error or retry exhaustion.
            (False, None) on non-gRPC exception, or if no longer wanted.
        """
        for attempt in range(_RPC_MAX_RETRIES + 1):
            try:
                async with self._controller_stub() as controller:
                    # Channel setup also awaits; check immediately before every send.
                    if not wanted():
                        logger.debug("Not going on to %s: no longer wanted", description)
                        return False, None
                    await rpc_call(controller)
                return True, None
            except grpc.aio.AioRpcError as e:
                if e.code() in non_retryable_codes:
                    return False, e.code()
                if e.code() in _TRANSIENT_GRPC_CODES and attempt < _RPC_MAX_RETRIES:
                    backoff = _rpc_backoff(attempt)
                    logger.warning(
                        "Transient error %s (attempt %d/%d), retrying in %.1fs: %s",
                        description,
                        attempt + 1,
                        _RPC_MAX_RETRIES + 1,
                        backoff,
                        e,
                    )
                    async with self.inputs.cancel_when(lambda _: not wanted()):
                        await anyio.sleep(backoff)
                    continue
                logger.exception("Failed to %s", description)
                return False, e.code()
            except Exception as e:  # noqa: BLE001
                logger.error("Failed to %s: %s", description, e)
                return False, None
        return False, None

    async def _send_report_status_rpc(self, request: jumpstarter_pb2.ReportStatusRequest) -> bool:
        """Send ReportStatus RPC to the controller with retry on transient errors.

        Returns:
            True if the RPC succeeded, False if unsupported or retries exhausted
        """
        ok, code = await self._retry_rpc(
            lambda ctrl: ctrl.ReportStatus(request, timeout=_RPC_TIMEOUT),
            "report status",
            non_retryable_codes=frozenset({grpc.StatusCode.UNIMPLEMENTED}),
        )
        if not ok and code == grpc.StatusCode.UNIMPLEMENTED:
            # Legacy support: ReportStatus added Nov 2025 (commit b76f6c87).
            # All production controllers support it; safe to remove in future versions.
            logger.warning("ReportStatus not supported by controller, status updates will be skipped")
        return ok

    async def _drain_status_reports(self):
        """Background task that sends status updates to the controller.

        Runs during serve() to make report_status non-blocking. Uses "latest wins"
        semantics: if multiple status updates arrive while retrying, only the most
        recent one is sent. This prevents blocking the client connection path when
        the controller is temporarily unreachable.
        """
        while True:
            await self._status_rpc_event.wait()
            self._status_rpc_event = Event()  # Reset for next update
            request = self._pending_status_request
            if request and await self._send_report_status_rpc(request):
                logger.info(
                    "Updated status to %s: %s",
                    ExporterStatus.from_proto(request.status),
                    request.message,
                )

    def _resend_status(self) -> None:
        """A report can be lost in an outage, and the controller takes an exporter that was away for offline."""
        self._status_rpc_event.set()

    async def report_status(self, status: ExporterStatus, message: str = "", session: Session | None = None):
        """Report the exporter status to the controller, and to the clients of the lease's session."""
        self._exporter_status = status
        if session is not None:
            session.update_status(status, message)

        if self._standalone:
            logger.debug("Updated status to %s: %s (standalone, no controller)", status, message)
            return
        if status == ExporterStatus.AVAILABLE and self.inputs.latest.stop is not StopMode.NONE:
            logger.debug("Not reporting %s: the exporter is stopping and takes no other lease", status)
            return

        request = jumpstarter_pb2.ReportStatusRequest(
            status=status.to_proto(),
            message=message,
        )

        if self._status_drain_active:
            # During serve(): enqueue for background drain (non-blocking)
            self._pending_status_request = request
            self._status_rpc_event.set()
        else:
            # Outside serve() (registration, unregistration): send directly
            if await self._send_report_status_rpc(request):
                logger.info("Updated status to %s: %s", status, message)

    async def record_hook(self, key: LeaseKey, hook: HookType, state: HookState) -> bool:
        """Write a hook's state to the controller's record; False if it was refused or given up on.

        Tries for as long as the controller cannot store it, or until the stop grace is over.
        Once the exporter is stopping it does not try to record a start, as the hook is not to run.
        """

        def is_pointless(inputs: Inputs) -> bool:
            return inputs.stopping and isinstance(state, Running)

        request = update_request(key.name, key.uid, hook, state)
        description = f"{HOOK_NAMES[hook]} hook of lease {key.name} as {state.phase.name.lower()}"
        attempt = 0
        while True:
            try:
                async with self._controller_stub() as controller:
                    await controller.UpdateLeaseHooks(request, timeout=_RPC_TIMEOUT)
                return True
            except (grpc.aio.AioRpcError, CertificateDiscoveryError, OSError) as error:
                if isinstance(error, grpc.aio.AioRpcError) and error.code() in _RECORD_REFUSED_CODES:
                    logger.warning("Controller refused to record %s: %s", description, error.details())
                    return False
                logger.warning("Could not record %s, attempt %d: %s", description, attempt + 1, error)
            async with self.inputs.cancel_when(is_pointless):
                await sleep(_rpc_backoff(attempt))
            if is_pointless(self.inputs.latest):
                logger.warning("Giving up on recording %s: the exporter is stopping", description)
                return False
            attempt += 1

    async def release_lease(self, key: LeaseKey) -> None:
        """Ask the controller to end the lease, unless it has ended.

        Only for a hook that failed with on_failure='endLease'. Ordinary hook
        completion, client disconnection, and exporter cleanup must not request
        release; the client or controller ends those leases.

        Uses the named ReleaseLease RPC, supported for exporters since controller
        v0.9.0, so retries cannot target a replacement lease.
        """
        if self._standalone:
            return
        if self._controller_stream_failed:
            logger.info("Skipping lease-release RPC after controller stream failure")
            return

        ok, _ = await self._retry_rpc(
            lambda ctrl: ctrl.ReleaseLease(jumpstarter_pb2.ReleaseLeaseRequest(name=key.name), timeout=_RPC_TIMEOUT),
            "release lease",
            wanted=lambda: self.inputs.latest.holds(key) and not self.inputs.latest.stopping,
        )
        if ok:
            logger.info("Released lease %s via ReleaseLease RPC", key.name)
        elif self.inputs.latest.holds(key):
            logger.warning("Failed to release lease %s; its client or the controller has to end it", key.name)

    async def _unregister_with_controller(self):
        """Safely unregister from controller with timeout and error handling."""
        if not (self._registered and self._unregister) or self._controller_stream_failed:
            return

        logger.info("Unregistering exporter with controller")
        try:
            with move_on_after(10):  # 10 second timeout
                channel = await self.channel_factory(self.token)
                try:
                    controller = jumpstarter_pb2_grpc.ControllerServiceStub(channel)
                    await self.report_status(ExporterStatus.OFFLINE, "Exporter shutting down")
                    await controller.Unregister(
                        jumpstarter_pb2.UnregisterRequest(
                            reason="Exporter shutdown",
                        )
                    )
                    logger.info("Controller unregistration completed successfully")
                finally:
                    with CancelScope(shield=True):
                        await channel.close()
        except Exception as e:  # noqa: BLE001
            logger.error("Error during controller unregistration: %s", e)

    @asynccontextmanager
    async def __asynccontextmanager__(self) -> AsyncGenerator[Self]:
        try:
            yield self
        finally:
            try:
                await self._unregister_with_controller()
            except Exception:
                logger.exception("Error during exporter cleanup")
                # Don't re-raise to avoid masking the original exception

    async def _handle_client_conn(
        self, path: str, endpoint: str, token: str, tls_config: TLSConfigV1Alpha1, grpc_options: dict[str, Any] | None
    ) -> None:
        """Handle a single client connection by proxying between session and router.

        This method establishes a connection from the local session Unix socket to the
        router endpoint, creating a bidirectional proxy that allows the client to
        communicate with the device through the router infrastructure.

        Args:
            path: Unix socket path where the session is serving
            endpoint: Router endpoint URL to connect to
            token: Authentication token for the router connection
            tls_config: TLS configuration for secure router communication
            grpc_options: Optional gRPC channel options for the router connection

        Note:
            This is a private method spawned as a concurrent task by _accept_clients()
            for each incoming connection request. It runs until the client disconnects
            or an error occurs.
        """
        try:
            logger.debug("Connecting to session socket at %s", path)
            async with await connect_unix(path) as stream:
                logger.debug("Connected to session, bridging to router at %s", endpoint)
                async with connect_router_stream(endpoint, token, stream, tls_config, grpc_options):
                    logger.debug("Router stream established, forwarding traffic")
        except Exception as e:  # noqa: BLE001
            logger.warning("Failed to handle client connection: %s", e)

    @asynccontextmanager
    async def session(self):
        """Create and manage an exporter Session context for initial registration.

        Yields:
            tuple[Session, str]: A tuple of (session, socket_path) for use in lease handling.
        """
        with Session(
            uuid=self.uuid,
            labels=self.labels,
            exporter_name=self.exporter_name,
            root_device=self.device_factory(),
            motd=self.motd,
            # The exporter may be about to go on with a lease.
            reset_device=False,
        ) as session:
            # Create a Unix socket
            async with session.serve_unix_async() as path:
                # Create a gRPC channel to the controller via the socket
                async with grpc.aio.secure_channel(
                    f"unix://{path}", grpc.local_channel_credentials(grpc.LocalConnectionType.UDS)
                ) as channel:
                    # Register the exporter with the controller
                    await self._register_with_controller(channel)
                yield session, path

    @asynccontextmanager
    async def session_for_lease(self, *, reset_device: bool):
        """Create and manage an exporter Session context with separate hook socket.

        This creates two Unix sockets:
        - Main socket: For client gRPC connections (LogStream, driver calls, etc.)
        - Hook socket: For hook subprocess j commands (isolated to prevent SSL corruption)

        The separation prevents SSL frame corruption that occurs when multiple gRPC
        connections share the same socket simultaneously.

        Note: Registration with the controller is handled once during serve() via
        self.session(). Per-lease sessions do not re-register to avoid spurious
        status updates that can tear down the session prematurely.

        Yields:
            tuple[Session, str, str]: A tuple of (session, main_socket_path, hook_socket_path)
        """
        logger.info("Creating new session for lease")
        with Session(
            uuid=self.uuid,
            labels=self.labels,
            exporter_name=self.exporter_name,
            root_device=self.device_factory(),
            motd=self.motd,
            reset_device=reset_device,
        ) as session:
            # Create dual Unix sockets - one for clients, one for hooks
            async with session.serve_unix_with_hook_socket_async() as (main_path, hook_path):
                logger.info("Session serving on main=%s, hook=%s", main_path, hook_path)
                yield session, main_path, hook_path
        logger.info("Session closed")

    @asynccontextmanager
    async def _lease_session(
        self, lease: LeaseContext, *, reset_device: bool
    ) -> AsyncGenerator[DisconnectClients]:
        """Open a session for the lease and let clients connect to it through the router."""
        assert self._tg is not None
        async with self.session_for_lease(reset_device=reset_device) as (session, socket_path, hook_socket_path):
            with self._attached(lease, session, socket_path, hook_socket_path):
                closed = Event()
                clients = await self._tg.start(self._accept_clients, lease, closed)

                async def disconnect_clients() -> None:
                    clients.cancel()
                    await closed.wait()

                try:
                    yield disconnect_clients
                finally:
                    await disconnect_clients()

    @contextmanager
    def _attached(
        self, lease: LeaseContext, session: Session, socket_path: str, hook_socket_path: str
    ) -> Generator[None]:
        """Serve the lease through the session."""
        lease.session, lease.socket_path, lease.hook_socket_path = session, socket_path, hook_socket_path
        session.lease_context = lease
        session.on_end_session = partial(self.inputs.request_end_session, lease.key)
        self._lease_context = lease
        try:
            yield
        finally:
            self._lease_context = None

    async def _accept_clients(
        self, lease: LeaseContext, closed: Event, *, task_status: TaskStatus[CancelScope] = TASK_STATUS_IGNORED
    ) -> None:
        """Connect the lease's clients until cancelled, taking new ones while the lease is held.

        Runs in the task group of the background tasks: if it fails, the exporter
        stops as it does when one of those fails.
        """
        # Holds connections of clients that dial before setup is over.
        dials_tx, dials_rx = create_memory_object_stream[jumpstarter_pb2.ListenResponse](max_buffer_size=10)
        try:
            async with dials_tx, dials_rx, create_task_group() as clients:
                task_status.started(clients.cancel_scope)
                released = self.inputs.cancel_when(lambda inputs: not inputs.holds(lease.key))
                async with released, create_task_group() as listening:
                    listening.start_soon(
                        self._retry_stream, "Listen", self._listen_stream_factory(lease.key.name), dials_tx
                    )
                    await lease.accepts_clients.wait()
                    async for request in dials_rx:
                        logger.info(
                            "Handling new connection request on lease %s (router=%s)",
                            lease.key.name,
                            request.router_endpoint,
                        )
                        clients.start_soon(
                            self._handle_client_conn,
                            lease.socket_path,
                            request.router_endpoint,
                            request.router_token,
                            self.tls,
                            self.grpc_options,
                        )
        finally:
            closed.set()

    async def _run_lifecycle(self, open_session: OpenSession) -> None:
        """Run the lifecycle to its end.

        Cancelling this, which also happens when a background task fails, stops
        the lifecycle rather than cancelling it, so its lease is still cleaned up.
        """
        finished = Event()

        async def run() -> None:
            with CancelScope(shield=True):
                try:
                    async with create_task_group() as shielded:
                        shielded.start_soon(self._limit_stop_grace)
                        await Lifecycle(self, open_session).run()
                        shielded.cancel_scope.cancel()
                finally:
                    finished.set()

        async with create_task_group() as tg:
            tg.start_soon(run)
            try:
                await finished.wait()
            finally:
                self.inputs.request_stop(StopMode.NOW)

    async def _limit_stop_grace(self) -> None:
        await self.inputs.wait_until(lambda inputs: inputs.stopping)
        await sleep(self.stop_grace)
        logger.warning("Cutting off what is still running %gs after the request to stop", self.stop_grace)
        self.inputs.request_stop(StopMode.FORCE)

    async def serve(self):
        """Serve the exporter, handling leases until stopped."""
        # Set exporter identity before anything else so every log line (including
        # registration and telemetry setup) carries the correct exporter name.
        set_log_context(exporter=self.exporter_name)
        async with self.session():
            pass
        try:
            async with create_task_group() as tg:
                self._tg = tg
                self._start_background_tasks(tg)
                await self._run_lifecycle(self._lease_session)
                tg.cancel_scope.cancel()
        finally:
            if self.exit_on_lease_end:
                # Ensure the runtime container exits whenever this exporter is
                # configured for ExitAndReplace (covers hook on_failure=exit and
                # other stop paths that skip the lease-end branch above).
                await to_thread.run_sync(shutdown_runtime_sidecar)
            self._tg = None
            self._status_drain_active = False
            clear_log_context()

        # Flush any remaining telemetry entries before the process exits.
        if self._telemetry_handler is not None:
            logging.getLogger().removeHandler(self._telemetry_handler)
            await self._telemetry_handler.close_async()
            self._telemetry_handler = None
        if self._telemetry_channel is not None:
            await self._telemetry_channel.close()
            self._telemetry_channel = None
        self._metrics_stream = None
        self._telemetry_credential = None

    def _start_background_tasks(self, tg: TaskGroup) -> None:
        """Start the tasks that keep the exporter in touch with the controller."""
        self._status_rpc_event = Event()
        self._pending_status_request = None
        self._status_drain_active = True
        tg.start_soon(self._drain_status_reports)
        self._start_telemetry_tasks(tg)
        tg.start_soon(partial(
            self._retry_stream,
            "Status",
            self._status_stream_factory(),
            self.inputs,
            outage_budget=self.status_stream_retry_timeout,
            on_reconnect=self._resend_status,
        ))
        tg.start_soon(self._token_refresh_loop)

    def _start_telemetry_tasks(self, tg: TaskGroup) -> None:
        """Start PushLogs flush, MetricsStream and token renewal next to the control-plane tasks."""
        if self._telemetry_handler is not None:
            tg.start_soon(self._telemetry_handler.flush_loop)
        if self._metrics_stream is not None:
            tg.start_soon(self._metrics_stream.run)
        if self._telemetry_credential is not None:
            tg.start_soon(self._telemetry_credential.renew, self._get_service_endpoints)

    async def serve_standalone_tcp(
        self,
        host: str,
        port: int,
        *,
        tls_credentials: grpc.ServerCredentials | None = None,
        interceptors: list | None = None,
    ) -> None:
        """Serve the exporter on a TCP address without a controller (standalone mode).

        The exporter serves a single lease, which lasts until stop(), with one
        session on host:port (and a temporary Unix socket for hook j commands).
        """
        self._standalone = True
        set_log_context(exporter=self.exporter_name)
        self.inputs.assign("standalone")
        await self._run_lifecycle(partial(
            self._standalone_session, host, port, tls_credentials=tls_credentials, interceptors=interceptors
        ))

    @asynccontextmanager
    async def _standalone_session(
        self,
        host: str,
        port: int,
        lease: LeaseContext,
        *,
        reset_device: bool,
        tls_credentials: grpc.ServerCredentials | None,
        interceptors: list | None,
    ) -> AsyncGenerator[DisconnectClients]:
        async def leave_clients_connected() -> None:
            """They connect to the session itself, until it closes."""

        with (
            TemporarySocket() as hook_path,
            Session(
                uuid=self.uuid,
                labels=self.labels,
                exporter_name=self.exporter_name,
                root_device=self.device_factory(),
                motd=self.motd,
                reset_device=reset_device,
            ) as session,
            self._attached(lease, session, str(hook_path), str(hook_path)),
        ):
            async with session.serve_tcp_and_unix_async(
                host, port, str(hook_path),
                tls_credentials=tls_credentials,
                interceptors=interceptors,
            ):
                yield leave_clients_connected
