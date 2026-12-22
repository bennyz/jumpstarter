"""What the exporter has been told: its lease, the end of a session, a request to stop."""

import logging
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace

from anyio import Event, create_task_group
from jumpstarter_protocol import jumpstarter_pb2

from jumpstarter.exporter.hook_record import HookRecord
from jumpstarter.exporter.lease_steps import StopMode

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class LeaseKey:
    """One assignment of a lease to this exporter."""

    name: str
    uid: str = ""
    """Empty from controllers older than v0.10, which do not send it."""
    number: int = 0
    """Counts assignments, which tells a name that is assigned again apart without a UID."""

    def __str__(self) -> str:
        return self.name


@dataclass(frozen=True)
class Assignment:
    key: LeaseKey
    client_name: str = ""
    context: Mapping[str, str] = field(default_factory=dict)

    def __str__(self) -> str:
        return f"{self.key} (client {self.client_name})"


@dataclass(frozen=True)
class Inputs:
    assignment: Assignment | None = None
    assignment_known: bool = False
    """False until the exporter is first told whether it has a lease."""
    hook_record: HookRecord | None = None
    """None if the controller does not keep one: it is older than v0.10, or there is none."""
    end_session: LeaseKey | None = None
    """The assignment whose client last asked to end its session."""
    stop: StopMode = StopMode.NONE

    @property
    def stopping(self) -> bool:
        """Whether the exporter stops without waiting for its lease to end."""
        return self.stop >= StopMode.NOW

    def holds(self, key: LeaseKey | None) -> bool:
        """Whether the lease is still assigned to this exporter."""
        return self.assignment is not None and self.assignment.key == key


class InputBuffer:
    """The latest inputs. Requests stay, so one made while the exporter is busy is not lost.

    Read `latest` when deciding, never a copy from before an await.
    """

    def __init__(self) -> None:
        self.latest = Inputs()
        self._changed = Event()
        self._assignments = 0

    async def changed(self) -> None:
        """Wait for the next change."""
        await self._changed.wait()

    async def wait_until(self, condition: Callable[[Inputs], bool]) -> Inputs:
        while not condition(self.latest):
            await self.changed()
        return self.latest

    @asynccontextmanager
    async def cancel_when(self, condition: Callable[[Inputs], bool]) -> AsyncGenerator[None]:
        """Run the block, but cut it off once the condition holds."""
        async with create_task_group() as tg:

            async def watch() -> None:
                await self.wait_until(condition)
                tg.cancel_scope.cancel()

            tg.start_soon(watch)
            yield
            tg.cancel_scope.cancel()

    def assign(
        self, name: str, *, uid: str = "", client_name: str = "", context: Mapping[str, str] | None = None
    ) -> None:
        current = self.latest.assignment
        if current is None or (current.key.name, current.key.uid) != (name, uid):
            self._assignments += 1
        key = LeaseKey(name, uid, self._assignments)
        self._publish(assignment=Assignment(key, client_name, dict(context or {})), assignment_known=True)

    def release(self) -> None:
        self._publish(assignment=None, assignment_known=True)

    def request_stop(self, mode: StopMode) -> None:
        self._publish(stop=max(mode, self.latest.stop))

    def request_end_session(self, key: LeaseKey) -> None:
        self._publish(end_session=key)

    async def send(self, status: jumpstarter_pb2.StatusResponse) -> None:
        """Take an update from the controller's Status stream."""
        # Published first: whoever sees the assignment also sees how far its hooks got.
        self._publish(hook_record=HookRecord.from_proto(status.lease_hooks) if status.HasField("lease_hooks") else None)
        if status.leased and status.lease_name:
            self.assign(
                status.lease_name, uid=status.lease_uid, client_name=status.client_name, context=status.context
            )
        else:
            self.release()

    def _publish(self, **changes) -> None:
        before, self.latest = self.latest, replace(self.latest, **changes)
        for name in changes:
            old, new = getattr(before, name), getattr(self.latest, name)
            if old != new:
                logger.info("Input %s: %s -> %s", name, old, new)
        changed, self._changed = self._changed, Event()
        changed.set()
