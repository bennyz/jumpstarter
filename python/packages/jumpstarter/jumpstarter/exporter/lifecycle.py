"""The exporter's lifecycle: one task that takes leases one at a time, one step at a time.

Every decision about a lease is made by next_step (lease_steps.py). This module performs
the steps. Other tasks (the Status stream, EndSession calls, signals) only publish what
they learn to the InputBuffer, so nothing here runs concurrently with a step.

A lease that is resumable can outlive the exporter process. The controller then has each
hook on record before it starts, and its outcome before anything else happens.
"""

import logging
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Protocol, assert_never

from anyio import move_on_after

from jumpstarter.common import ExporterStatus, LeaseHookPhase
from jumpstarter.exporter.hooks import HOOK_NAMES, HookExecutionError, HookType
from jumpstarter.exporter.inputs import Inputs, LeaseKey
from jumpstarter.exporter.lease_context import LeaseContext
from jumpstarter.exporter.lease_steps import (
    HookState,
    LeaseRecord,
    Step,
    next_step,
    reported_status,
    start_hook,
)
from jumpstarter.logging import clear_log_context, set_log_context

if TYPE_CHECKING:
    from jumpstarter.exporter.exporter import Exporter

logger = logging.getLogger(__name__)

_FAILURE_SHOWN_FOR = 1.0
"""Seconds a client that polls the status gets to see why its lease is about to end."""


class OpenSession(Protocol):
    def __call__(self, lease: LeaseContext, *, reset_device: bool) -> AbstractAsyncContextManager[None]:
        """Open the session a lease is served through; leaving it closes everything that used it."""
        ...


@dataclass
class Lifecycle:
    exporter: "Exporter"
    open_session: OpenSession

    def __post_init__(self) -> None:
        self.inputs = self.exporter.inputs

    async def run(self) -> None:
        """Serve one lease after the other until the exporter is told to stop."""
        await self.inputs.wait_until(lambda inputs: inputs.assignment_known or inputs.stop is not None)
        lease = self._lease_left_behind() or await self._next_lease(None)
        while lease is not None:
            logger.info("Starting on lease %s", lease.key.name)
            if self.exporter.exit_on_lease_end:
                self.exporter.drain()
            await self._run_lease(lease)
            clear_log_context()
            set_log_context(exporter=self.exporter.exporter_name)
            lease = await self._next_lease(lease.key)

    def _lease_left_behind(self) -> LeaseContext | None:
        """The previous exporter process's lease, if it ended before that could clean up after it."""
        inputs = self.inputs.latest
        record = inputs.hook_record
        if record is None or inputs.assignment is not None:
            return None
        key = LeaseKey(record.lease_name, record.lease_uid)
        lease = LeaseContext(key, record.client_name, record.hooks, resumable=True)
        if self._next_step(lease) is Step.CLOSE:
            return None
        set_log_context(lease_id=key.name, client=lease.client_name)
        return lease

    async def _next_lease(self, last: LeaseKey | None) -> LeaseContext | None:
        """Wait for a lease other than the last one; None if the exporter is to stop."""

        def idle(inputs: Inputs) -> bool:
            return inputs.stop is None and (inputs.assignment is None or inputs.assignment.key == last)

        if idle(self.inputs.latest) and self.exporter.status != ExporterStatus.AVAILABLE:
            await self.exporter.report_status(ExporterStatus.AVAILABLE, "Available for new lease")
        inputs = await self.inputs.wait_until(lambda inputs: not idle(inputs))
        if inputs.stop is not None or inputs.assignment is None:
            return None
        key, client_name = inputs.assignment.key, inputs.assignment.client_name
        # The lease's own context comes first, so it cannot replace the names below.
        set_log_context(
            **{
                **inputs.assignment.context,
                "exporter": self.exporter.exporter_name,
                "lease_id": key.name,
                "client": client_name,
            }
        )
        record = inputs.hook_record
        if record is None or not self.exporter.records_lease_hooks:
            return LeaseContext(key, client_name)
        is_known = (record.lease_name, record.lease_uid) == (key.name, key.uid)
        return LeaseContext(key, client_name, record.hooks if is_known else LeaseRecord(), resumable=True)

    async def _run_lease(self, lease: LeaseContext) -> None:
        if (first := self._next_step(lease)) is Step.CLOSE:
            return
        async with self.open_session(lease, reset_device=first is Step.SET_UP):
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
            stopping=inputs.stopping,
            resumable=lease.resumable,
        )

    async def _perform(self, step: Step, lease: LeaseContext) -> None:
        match step:
            case Step.SET_UP:
                await self._run_hook(lease, "before_lease")
            case Step.SERVE:
                await self._report(lease)
                await self._while_next_step_is(step, lease)
            case Step.CLEAN_UP:
                await self._close_setup(lease)
                await self._run_hook(lease, "after_lease")
                await self._report(lease)
            case Step.RELEASE:
                await self._report(lease)
                with move_on_after(_FAILURE_SHOWN_FOR):
                    await self._while_next_step_is(step, lease)
                await self.exporter.release_lease(lease.key)
                lease.record = replace(lease.record, release_requested=True)
            case Step.HOLD:
                await self._report(lease)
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

    async def _run_hook(self, lease: LeaseContext, hook: HookType) -> None:
        self._update_client(lease)
        state = self._start_hook(lease, hook)
        if not await self._record(lease, hook, state):
            return
        if not state.finished:
            await self._report(lease)
            state = replace(await self._execute_hook(lease, hook), attempts=state.attempts)
            if not state.finished:
                return
            await self._record(lease, hook, state)
        if state.on_failure == "exit":
            self.exporter.stop(wait_for_lease_exit=True, should_unregister=True, exit_code=1)

    def _start_hook(self, lease: LeaseContext, hook: HookType) -> HookState:
        if hook == "after_lease" and lease.record.setup_gave_up:
            return HookState(LeaseHookPhase.SKIPPED, message="beforeLease hook failed")
        cut_off: HookState | None = getattr(lease.record, hook)
        state = start_hook(HOOK_NAMES[hook], cut_off, self.exporter.hook_config(hook))
        if cut_off is not None:
            outcome = f"starting attempt {state.attempts}" if not state.finished else state.message
            logger.warning(
                "%s hook of lease %s was cut off by an exporter restart: %s", HOOK_NAMES[hook], lease.key.name, outcome
            )
        return state

    async def _close_setup(self, lease: LeaseContext) -> None:
        """Mark a setup that was cut off as failed; cleanup can start only after setup has finished.

        If the controller did not get the start of the last attempt, it has the one before.
        """
        before = lease.record.before_lease
        assert before is not None
        if before.finished:
            return
        for attempts in range(before.attempts, 0, -1):
            state = HookState(LeaseHookPhase.FAILED, message="beforeLease hook was cut off", attempts=attempts)
            if await self._record(lease, "before_lease", state):
                return

    async def _record(self, lease: LeaseContext, hook: HookType, state: HookState) -> bool:
        """Write down a hook's state, with the controller too if the lease is resumable."""
        # Before the write, which can reach the controller even if its reply is lost.
        lease.record = replace(lease.record, **{hook: state})
        if not lease.resumable or await self.exporter.record_hook(lease.key, hook, state):
            return True
        lease.record = replace(lease.record, refused=True)
        return False

    async def _execute_hook(self, lease: LeaseContext, hook: HookType) -> HookState:
        """Run the hook's script. Stopping the exporter cuts setup off, but lets cleanup finish."""
        if hook == "after_lease":
            return await self._hook_outcome(lease, hook)
        state = HookState(LeaseHookPhase.RUNNING)
        async with self.inputs.cancel_when(lambda inputs: inputs.stopping):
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

    async def _report(self, lease: LeaseContext) -> None:
        status = reported_status(lease.record)
        if status != lease.reported:
            lease.reported = status
            await self.exporter.report_status(*status, lease.session)
        if status[0] is not ExporterStatus.BEFORE_LEASE_HOOK:
            lease.accepts_clients.set()
