"""Tests for the exporter's calls to the controller: status reports, lease release, stopping its runtime.

How leases are served is tested in lifecycle_test.py.
"""

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import grpc
import pytest
from anyio import Event

from jumpstarter.common import ExporterStatus
from jumpstarter.config.tls import TLSConfigV1Alpha1
from jumpstarter.exporter.exporter import (
    _RPC_BACKOFF_BASE,
    _RPC_BACKOFF_CAP,
    _RPC_MAX_RETRIES,
    _RPC_TIMEOUT,
    Exporter,
)

pytestmark = pytest.mark.anyio


def make_exporter() -> Exporter:
    return Exporter(
        exporter_name="test-exporter",
        channel_factory=AsyncMock(),
        device_factory=MagicMock(),
        labels={},
        tls=TLSConfigV1Alpha1(),
    )


def test_exporter_name_property_reads_exporter_name():
    exporter = make_exporter()
    assert exporter.labels == {}
    assert exporter.name == "test-exporter"


def _setup_mock_controller_stub(exporter, side_effect=None):
    """Helper to set up mock controller stub for testing ReportStatus.

    Returns:
        tuple: (mock_controller, stub_context_manager)
    """
    mock_controller = AsyncMock()
    if side_effect is not None:
        mock_controller.ReportStatus = AsyncMock(side_effect=side_effect)

    stub_ctx = AsyncMock()
    stub_ctx.__aenter__ = AsyncMock(return_value=mock_controller)
    stub_ctx.__aexit__ = AsyncMock(return_value=False)

    return mock_controller, stub_ctx


class TestReportStatusGrpcErrorHandling:
    async def test_unimplemented_grpc_error_logs_warning(self, caplog):
        """When ReportStatus returns UNIMPLEMENTED, a warning is logged
        instead of an error."""
        exporter = make_exporter()

        error = grpc.aio.AioRpcError(
            code=grpc.StatusCode.UNIMPLEMENTED,
            initial_metadata=grpc.aio.Metadata(),
            trailing_metadata=grpc.aio.Metadata(),
            details="Method not implemented",
        )
        mock_controller, stub_ctx = _setup_mock_controller_stub(exporter, side_effect=error)

        with (
            patch.object(exporter, "_controller_stub", return_value=stub_ctx),
            caplog.at_level(logging.WARNING, logger="jumpstarter.exporter.exporter"),
        ):
            await exporter.report_status(ExporterStatus.AVAILABLE, "test")

        warning_msgs = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert any("ReportStatus not supported" in r.message for r in warning_msgs), (
            f"Expected warning about ReportStatus not supported, got: {[r.message for r in caplog.records]}"
        )
        # Ensure no ERROR-level log was emitted
        error_msgs = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert len(error_msgs) == 0, (
            f"No error should be logged for UNIMPLEMENTED, got: {[r.message for r in error_msgs]}"
        )
        # Ensure no retry - UNIMPLEMENTED should fail fast
        assert mock_controller.ReportStatus.call_count == 1

    async def test_other_grpc_error_logs_error(self, caplog):
        """When ReportStatus returns a gRPC error other than UNIMPLEMENTED,
        it retries and eventually logs at ERROR level."""
        exporter = make_exporter()

        error = grpc.aio.AioRpcError(
            code=grpc.StatusCode.UNAVAILABLE,
            initial_metadata=grpc.aio.Metadata(),
            trailing_metadata=grpc.aio.Metadata(),
            details="Service unavailable",
        )
        mock_controller, stub_ctx = _setup_mock_controller_stub(exporter, side_effect=error)

        with (
            patch.object(exporter, "_controller_stub", return_value=stub_ctx),
            patch("anyio.sleep") as mock_sleep,
            caplog.at_level(logging.DEBUG, logger="jumpstarter.exporter.exporter"),
        ):
            await exporter.report_status(ExporterStatus.AVAILABLE, "test")

        # Should log retry warnings (_RPC_MAX_RETRIES)
        warning_msgs = [r for r in caplog.records if r.levelno == logging.WARNING]
        retry_warnings = [r for r in warning_msgs if "Transient error" in r.message]
        assert len(retry_warnings) == _RPC_MAX_RETRIES, (
            f"Expected {_RPC_MAX_RETRIES} retry warnings, got: {len(retry_warnings)}"
        )

        # Verify exponential backoff with cap at _RPC_BACKOFF_CAP
        backoff_values = [call.args[0] for call in mock_sleep.call_args_list]
        expected_backoffs = [min(_RPC_BACKOFF_BASE * (2**i), _RPC_BACKOFF_CAP) for i in range(_RPC_MAX_RETRIES)]
        assert backoff_values == expected_backoffs, f"Expected {expected_backoffs}, got: {backoff_values}"

        # _RPC_MAX_RETRIES + 1 total attempts
        assert mock_controller.ReportStatus.call_count == _RPC_MAX_RETRIES + 1

        # Eventually logs ERROR after exhausting retries
        error_msgs = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert any("Failed to report status" in r.message for r in error_msgs), (
            f"Expected error about failed status update, got: {[r.message for r in caplog.records]}"
        )
        # Ensure no WARNING about "not supported" was logged
        assert not any("ReportStatus not supported" in r.message for r in warning_msgs), (
            "UNAVAILABLE error should not produce 'not supported' warning"
        )

    @pytest.mark.parametrize("error_code", [
        grpc.StatusCode.UNAVAILABLE,
        grpc.StatusCode.DEADLINE_EXCEEDED,
    ])
    async def test_report_status_retries_on_transient_failure(self, error_code):
        """Transient gRPC errors (UNAVAILABLE, DEADLINE_EXCEEDED) are retried.
        If the error resolves before exhausting retries, the status is delivered."""
        exporter = make_exporter()

        transient_error = grpc.aio.AioRpcError(
            code=error_code,
            initial_metadata=grpc.aio.Metadata(),
            trailing_metadata=grpc.aio.Metadata(),
            details=f"{error_code.name} error",
        )

        delivered_statuses = []
        call_count = 0

        async def fail_twice_then_succeed(request, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count <= 2:
                raise transient_error
            # Third attempt succeeds
            delivered_statuses.append(ExporterStatus.from_proto(request.status))

        _mock_controller, stub_ctx = _setup_mock_controller_stub(exporter, side_effect=fail_twice_then_succeed)

        with patch.object(exporter, "_controller_stub", return_value=stub_ctx), \
                patch("anyio.sleep") as mock_sleep:
            await exporter.report_status(ExporterStatus.AVAILABLE, "test")

        # Status was delivered on the third attempt
        assert ExporterStatus.AVAILABLE in delivered_statuses
        assert call_count == 3

        # Verify exponential backoff for the 2 retries before success
        backoff_values = [call.args[0] for call in mock_sleep.call_args_list]
        assert backoff_values == [1.0, 2.0], f"Expected [1.0, 2.0], got: {backoff_values}"

    async def test_report_status_does_not_retry_non_transient_grpc_error(self):
        """Non-transient gRPC errors (PERMISSION_DENIED, INVALID_ARGUMENT, etc.)
        are not retried — fail fast."""
        exporter = make_exporter()

        permission_error = grpc.aio.AioRpcError(
            code=grpc.StatusCode.PERMISSION_DENIED,
            initial_metadata=grpc.aio.Metadata(),
            trailing_metadata=grpc.aio.Metadata(),
            details="Permission denied",
        )
        mock_controller, stub_ctx = _setup_mock_controller_stub(exporter, side_effect=permission_error)

        with patch.object(exporter, "_controller_stub", return_value=stub_ctx):
            await exporter.report_status(ExporterStatus.AVAILABLE, "test")

        # Called exactly once (no retry)
        assert mock_controller.ReportStatus.call_count == 1

    async def test_report_status_does_not_retry_non_grpc_exception(self):
        """Non-gRPC exceptions (ConnectionError, etc.) are not retried."""
        exporter = make_exporter()

        connection_error = ConnectionError("Network unreachable")
        mock_controller, stub_ctx = _setup_mock_controller_stub(exporter, side_effect=connection_error)

        with patch.object(exporter, "_controller_stub", return_value=stub_ctx):
            await exporter.report_status(ExporterStatus.AVAILABLE, "test")

        # Called exactly once (no retry)
        assert mock_controller.ReportStatus.call_count == 1

    async def test_rpc_timeout_parameter_passed(self):
        """Verify that timeout=_RPC_TIMEOUT is passed to gRPC calls."""
        exporter = make_exporter()

        captured_calls = []

        async def capture_call(*args, **kwargs):
            captured_calls.append(kwargs)

        mock_controller = AsyncMock()
        mock_controller.ReportStatus = AsyncMock(side_effect=capture_call)

        stub_ctx = AsyncMock()
        stub_ctx.__aenter__ = AsyncMock(return_value=mock_controller)
        stub_ctx.__aexit__ = AsyncMock(return_value=False)

        with patch.object(exporter, "_controller_stub", return_value=stub_ctx):
            await exporter.report_status(ExporterStatus.AVAILABLE, "test")

        # Verify timeout parameter was passed
        assert len(captured_calls) == 1
        assert "timeout" in captured_calls[0]
        assert captured_calls[0]["timeout"] == _RPC_TIMEOUT

    async def test_report_status_non_blocking_during_serve(self):
        """Verify report_status returns immediately when drain is active (serve running)."""
        exporter = make_exporter()

        # Simulate serve() drain active
        exporter._status_drain_active = True
        exporter._status_rpc_event = Event()
        exporter._pending_status_request = None

        # Call report_status — should return immediately without awaiting RPC
        await exporter.report_status(ExporterStatus.AVAILABLE, "test")

        # Verify it enqueued the request
        assert exporter._pending_status_request is not None
        assert exporter._pending_status_request.message == "test"
        assert exporter._status_rpc_event.is_set()

        # Now verify latest-wins: call again with different status
        exporter._status_rpc_event = Event()  # Reset
        await exporter.report_status(ExporterStatus.LEASE_READY, "ready")

        # The pending request should be replaced
        assert exporter._pending_status_request.message == "ready"
        assert ExporterStatus.from_proto(exporter._pending_status_request.status) == ExporterStatus.LEASE_READY


def _rpc_error(code):
    return grpc.aio.AioRpcError(code, grpc.aio.Metadata(), grpc.aio.Metadata(), "ReleaseLease fails")


class TestReleaseLease:
    """A lease is released by name, and only for as long as this exporter holds it."""

    @pytest.fixture
    def exporter(self):
        exporter = make_exporter()
        exporter.inputs.assign("old-lease")
        return exporter

    async def release(self, exporter, on_release=None, on_connect=None, on_backoff=None):
        """Release old-lease and return the names sent, checking that nothing else was."""
        key = exporter.inputs.latest.assignment.key
        controller, stub_ctx = _setup_mock_controller_stub(exporter)
        controller.ReleaseLease = AsyncMock(side_effect=on_release)

        async def connect():
            if on_connect:
                on_connect()
            return controller

        stub_ctx.__aenter__.side_effect = connect
        with (
            patch.object(exporter, "_controller_stub", return_value=stub_ctx),
            patch("anyio.sleep", side_effect=on_backoff),
        ):
            await exporter.release_lease(key)
        controller.ReportStatus.assert_not_awaited()
        return [call.args[0].name for call in controller.ReleaseLease.await_args_list]

    async def test_retries_a_transient_failure(self, exporter):
        errors = [_rpc_error(grpc.StatusCode.UNAVAILABLE), None]
        assert await self.release(exporter, on_release=errors) == ["old-lease"] * 2

    async def test_gives_up_after_the_last_retry(self, exporter, caplog):
        unavailable = _rpc_error(grpc.StatusCode.UNAVAILABLE)
        assert len(await self.release(exporter, on_release=unavailable)) == _RPC_MAX_RETRIES + 1
        assert "Failed to release lease old-lease" in caplog.text

    @pytest.mark.parametrize(
        "code",
        [
            grpc.StatusCode.PERMISSION_DENIED,
            grpc.StatusCode.INVALID_ARGUMENT,
            grpc.StatusCode.UNAUTHENTICATED,
            grpc.StatusCode.UNIMPLEMENTED,
        ],
    )
    async def test_rejected_release_is_not_repeated(self, exporter, code, caplog):
        assert await self.release(exporter, on_release=_rpc_error(code)) == ["old-lease"]
        assert "Failed to release lease old-lease" in caplog.text

    @pytest.mark.parametrize("change", ["replaced", "ended", "stopped"])
    @pytest.mark.parametrize("when", ["connecting", "backing off"])
    async def test_not_sent_once_the_lease_is_gone(self, exporter, change, when):
        async def change_lease(*_):
            apply()

        def apply():
            match change:
                case "replaced":
                    exporter.inputs.assign("new-lease")
                case "ended":
                    exporter.inputs.release()
                case "stopped":
                    exporter.stop()

        if when == "connecting":
            assert await self.release(exporter, on_connect=apply) == []
        else:
            unavailable = _rpc_error(grpc.StatusCode.UNAVAILABLE)
            sent = await self.release(exporter, on_release=unavailable, on_backoff=change_lease)
            assert sent == ["old-lease"]


class TestShutdownRuntimeSidecar:
    def test_noop_without_socket_env(self, monkeypatch):
        from jumpstarter.exporter.exporter import shutdown_runtime_sidecar

        monkeypatch.delenv("JUMPSTARTER_LAUNCHER_SOCKET", raising=False)
        assert shutdown_runtime_sidecar() is False

    def test_runs_shutdown_command(self, monkeypatch, tmp_path):
        from jumpstarter.exporter.exporter import shutdown_runtime_sidecar

        sock = tmp_path / "launcher.sock"
        sock.write_text("")  # path only; connect is mocked via subprocess
        binary = tmp_path / "jumpstarter-exec"
        binary.write_text("#!/bin/sh\nexit 0\n")
        binary.chmod(0o755)

        monkeypatch.setenv("JUMPSTARTER_LAUNCHER_SOCKET", str(sock))

        with patch("subprocess.run") as run:
            run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            assert shutdown_runtime_sidecar(binary=str(binary)) is True
            run.assert_called_once()
            args = run.call_args.args[0]
            assert args[0] == str(binary)
            assert args[1] == "shutdown"
            assert "--socket" in args
            assert str(sock) in args

    def test_falls_back_to_binary_beside_socket(self, monkeypatch, tmp_path):
        """When the default path is missing, use jumpstarter-exec next to the socket."""
        from pathlib import Path

        from jumpstarter.exporter.exporter import shutdown_runtime_sidecar

        sock = tmp_path / "launcher.sock"
        sock.write_text("")
        binary = tmp_path / "jumpstarter-exec"
        binary.write_text("#!/bin/sh\nexit 0\n")
        binary.chmod(0o755)

        monkeypatch.setenv("JUMPSTARTER_LAUNCHER_SOCKET", str(sock))

        real_is_file = Path.is_file

        def is_file_no_default(self):
            # Treat the packaged default path as absent so we exercise fallback.
            if str(self) == "/shared/jumpstarter-exec":
                return False
            return real_is_file(self)

        with (
            patch.object(Path, "is_file", is_file_no_default),
            patch("subprocess.run") as run,
        ):
            run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            assert shutdown_runtime_sidecar() is True
            assert run.call_args.args[0][0] == str(binary)

        monkeypatch.delenv("JUMPSTARTER_LAUNCHER_SOCKET", raising=False)
        with (
            patch.object(Path, "is_file", is_file_no_default),
            patch("subprocess.run") as run,
        ):
            run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            assert shutdown_runtime_sidecar(socket_path=str(sock)) is True
            assert run.call_args.args[0][0] == str(binary)

    def test_missing_binary_returns_false(self, monkeypatch, tmp_path):
        from jumpstarter.exporter.exporter import shutdown_runtime_sidecar

        sock = tmp_path / "launcher.sock"
        sock.write_text("")
        monkeypatch.setenv("JUMPSTARTER_LAUNCHER_SOCKET", str(sock))

        missing = tmp_path / "does-not-exist"
        assert shutdown_runtime_sidecar(binary=str(missing)) is False

    def test_file_not_found_returns_false(self, monkeypatch, tmp_path):
        from jumpstarter.exporter.exporter import shutdown_runtime_sidecar

        sock = tmp_path / "launcher.sock"
        sock.write_text("")
        binary = tmp_path / "jumpstarter-exec"
        binary.write_text("#!/bin/sh\nexit 0\n")
        binary.chmod(0o755)
        monkeypatch.setenv("JUMPSTARTER_LAUNCHER_SOCKET", str(sock))

        with patch("subprocess.run", side_effect=FileNotFoundError):
            assert shutdown_runtime_sidecar(binary=str(binary)) is False

    def test_permission_error_returns_false(self, monkeypatch, tmp_path):
        from jumpstarter.exporter.exporter import shutdown_runtime_sidecar

        sock = tmp_path / "launcher.sock"
        sock.write_text("")
        binary = tmp_path / "jumpstarter-exec"
        binary.write_text("#!/bin/sh\nexit 0\n")
        binary.chmod(0o755)
        monkeypatch.setenv("JUMPSTARTER_LAUNCHER_SOCKET", str(sock))

        with patch("subprocess.run", side_effect=PermissionError("denied")):
            assert shutdown_runtime_sidecar(binary=str(binary)) is False

    def test_timeout_returns_false(self, monkeypatch, tmp_path):
        import subprocess

        from jumpstarter.exporter.exporter import shutdown_runtime_sidecar

        sock = tmp_path / "launcher.sock"
        sock.write_text("")
        binary = tmp_path / "jumpstarter-exec"
        binary.write_text("#!/bin/sh\nexit 0\n")
        binary.chmod(0o755)
        monkeypatch.setenv("JUMPSTARTER_LAUNCHER_SOCKET", str(sock))

        with patch(
            "subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd=["jumpstarter-exec"], timeout=1),
        ):
            assert shutdown_runtime_sidecar(binary=str(binary), timeout=1.0) is False

    def test_nonzero_exit_returns_false(self, monkeypatch, tmp_path):
        from jumpstarter.exporter.exporter import shutdown_runtime_sidecar

        sock = tmp_path / "launcher.sock"
        sock.write_text("")
        binary = tmp_path / "jumpstarter-exec"
        binary.write_text("#!/bin/sh\nexit 0\n")
        binary.chmod(0o755)
        monkeypatch.setenv("JUMPSTARTER_LAUNCHER_SOCKET", str(sock))

        with patch("subprocess.run") as run:
            run.return_value = MagicMock(returncode=1, stdout="", stderr="boom")
            assert shutdown_runtime_sidecar(binary=str(binary)) is False
