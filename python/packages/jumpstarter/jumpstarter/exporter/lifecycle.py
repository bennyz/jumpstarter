"""The exporter's lifecycle: one task that takes leases one at a time, one step at a time.

Every decision about a lease is made by next_step (lease_steps.py). This module performs
the steps. Other tasks (the Status stream, EndSession calls, signals) only publish what
they learn to the InputBuffer, so nothing here runs concurrently with a step.
"""

import logging
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, assert_never

from anyio import move_on_after

from jumpstarter.common import ExporterStatus, LeaseHookPhase
from jumpstarter.exporter.hooks import HOOK_NAMES, HookExecutionError, HookType
from jumpstarter.exporter.inputs import Assignment, LeaseKey, StopMode
from jumpstarter.exporter.lease_context import LeaseContext
from jumpstarter.exporter.lease_steps import HookState, Step, next_step, reported_status
from jumpstarter.logging import clear_log_context, set_log_context

if TYPE_CHECKING:
    from jumpstarter.exporter.exporter import Exporter

logger = logging.getLogger(__name__)

_FAILURE_SHOWN_FOR = 1.0
"""Seconds a client that polls the status gets to see why its lease is about to end."""


@dataclass
class Lifecycle:
    exporter: "Exporter"
    open_session: Callable[[LeaseContext], AbstractAsyncContextManager[None]]
    """Opens the session a lease is served through, and closes everything that used it."""

    def __post_init__(self) -> None:
        self.inputs = self.exporter.inputs

    async def run(self) -> None:
        """Serve one lease after the other until the exporter is told to stop."""
        last = None
        while (assignment := await self._next_assignment(last)) is not None:
            last = assignment.key
            # The lease's own context comes first, so it cannot replace the names below.
            set_log_context(
                **{
                    **assignment.context,
                    "exporter": self.exporter.exporter_name,
                    "lease_id": last.name,
                    "client": assignment.client_name,
                }
            )
            logger.info("Starting new lease: %s", last.name)
            if self.exporter.exit_on_lease_end:
                self.exporter.drain()
            await self._run_lease(LeaseContext(last, assignment.client_name))
            clear_log_context()
            set_log_context(exporter=self.exporter.exporter_name)

    async def _next_assignment(self, last: LeaseKey | None) -> Assignment | None:
        """Wait for a lease other than the last one; None if the exporter is to stop."""
        if self.inputs.latest.stop is None and self.exporter.status != ExporterStatus.AVAILABLE:
            await self.exporter.report_status(ExporterStatus.AVAILABLE, "Available for new lease")
        inputs = await self.inputs.wait_until(
            lambda inputs: inputs.stop is not None or (inputs.assignment is not None and not inputs.holds(last))
        )
        return inputs.assignment if inputs.stop is None else None

    async def _run_lease(self, lease: LeaseContext) -> None:
        if self._next_step(lease) is Step.CLOSE:
            return
        async with self.open_session(lease):
            while (step := self._next_step(lease)) is not Step.CLOSE:
                logger.info("Lease %s: %s", lease.key.name, step.name)
                await self._perform(step, lease)
            logger.info("Lease %s: %s", lease.key.name, step.name)

    def _next_step(self, lease: LeaseContext) -> Step:
        inputs = self.inputs.latest
        return next_step(
            lease.record,
            held=inputs.holds(lease.key),
            end_session=inputs.end_session == lease.key,
            stopping=inputs.stop is StopMode.NOW,
        )

    async def _perform(self, step: Step, lease: LeaseContext) -> None:
        match step:
            case Step.SET_UP:
                await self._run_hook(lease, "before_lease", ExporterStatus.BEFORE_LEASE_HOOK)
            case Step.SERVE:
                await self._report_outcome(lease)
                await self._while_next_step_is(step, lease)
            case Step.CLEAN_UP:
                await self._run_hook(lease, "after_lease", ExporterStatus.AFTER_LEASE_HOOK)
                await self._report_outcome(lease)
            case Step.RELEASE:
                with move_on_after(_FAILURE_SHOWN_FOR):
                    await self._while_next_step_is(step, lease)
                await self.exporter.release_lease(lease.key)
                lease.record = replace(lease.record, release_requested=True)
            case Step.HOLD:
                await self._while_next_step_is(step, lease)
            case Step.CLOSE:
                raise AssertionError("a closed lease has no step to perform")
            case _:
                assert_never(step)

    async def _while_next_step_is(self, step: Step, lease: LeaseContext) -> None:
        while self._next_step(lease) is step:
            self._update_client(lease)
            await self.inputs.changed()

    def _update_client(self, lease: LeaseContext) -> None:
        """A lease can be transferred to another client."""
        assignment = self.inputs.latest.assignment
        if assignment is not None and assignment.key == lease.key and assignment.client_name != lease.client_name:
            lease.client_name = assignment.client_name
            set_log_context(client=lease.client_name)

    async def _run_hook(self, lease: LeaseContext, hook: HookType, running: ExporterStatus) -> None:
        self._update_client(lease)
        state = self._plan_hook(lease, hook)
        lease.record = replace(lease.record, **{hook: state})
        if state.finished:
            return
        await self.exporter.report_status(running, f"Running {HOOK_NAMES[hook]} hook", lease.session)
        state = await self._execute_hook(lease, hook)
        lease.record = replace(lease.record, **{hook: state})
        if state.on_failure == "exit":
            self.exporter.stop(wait_for_lease_exit=True, should_unregister=True, exit_code=1)

    def _plan_hook(self, lease: LeaseContext, hook: HookType) -> HookState:
        """Whether the hook runs now, or how it ends without running."""
        if hook == "after_lease" and lease.record.setup_gave_up:
            return HookState(LeaseHookPhase.SKIPPED, message="beforeLease hook failed")
        if self.exporter.hook_config(hook) is None:
            return HookState(LeaseHookPhase.SKIPPED, message=f"no {HOOK_NAMES[hook]} hook configured")
        return HookState(LeaseHookPhase.RUNNING)

    async def _execute_hook(self, lease: LeaseContext, hook: HookType) -> HookState:
        """Run the hook's script. Stopping the exporter cuts setup off, but lets cleanup finish."""
        if hook == "after_lease":
            return await self._hook_outcome(lease, hook)
        state = HookState(LeaseHookPhase.RUNNING)
        async with self.inputs.cancel_when(lambda inputs: inputs.stop is StopMode.NOW):
            state = await self._hook_outcome(lease, hook)
        if not state.finished:
            logger.warning("%s hook of lease %s cut off: the exporter is stopping", HOOK_NAMES[hook], lease.key.name)
        return state

    async def _hook_outcome(self, lease: LeaseContext, hook: HookType) -> HookState:
        executor = self.exporter.hook_executor
        assert executor is not None
        try:
            if hook == "before_lease":
                warning = await executor.execute_before_lease_hook(lease)
            else:
                warning = await executor.execute_after_lease_hook(lease)
        except HookExecutionError as error:
            logger.error("%s hook of lease %s failed: %s", HOOK_NAMES[hook], lease.key.name, error)
            return HookState(LeaseHookPhase.FAILED, on_failure=error.on_failure, message=str(error))
        except Exception as error:
            logger.exception("%s hook of lease %s failed unexpectedly", HOOK_NAMES[hook], lease.key.name)
            return HookState(LeaseHookPhase.FAILED, message=str(error))
        if warning:
            return HookState(LeaseHookPhase.FAILED, on_failure="warn", message=warning)
        return HookState(LeaseHookPhase.SUCCEEDED)

    async def _report_outcome(self, lease: LeaseContext) -> None:
        await self.exporter.report_status(*reported_status(lease.record), lease.session)
        lease.accepts_clients.set()
