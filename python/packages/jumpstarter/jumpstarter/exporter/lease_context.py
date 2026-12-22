"""What hooks, driver calls and the lifecycle need to know about the lease being served."""

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from anyio import Event

from jumpstarter.common import ExporterStatus
from jumpstarter.config.env import JMP_DRIVERS_ALLOW, JUMPSTARTER_HOST
from jumpstarter.exporter.inputs import LeaseKey
from jumpstarter.exporter.lease_steps import LeaseRecord, NotSetUp

if TYPE_CHECKING:
    from jumpstarter.exporter.session import Session


@dataclass
class LeaseContext:
    key: LeaseKey
    client_name: str = ""
    record: LeaseRecord = field(default_factory=NotSetUp)
    resumable: bool = False
    """The controller has the record too, so the lease can outlive this exporter process."""
    session: "Session | None" = None
    """Set while the lease's session is open, as are its sockets."""
    socket_path: str = ""
    hook_socket_path: str = ""  # Separate socket for hook j commands to avoid SSL corruption
    reported: tuple[ExporterStatus, str] | None = None
    """The status that was last reported for it."""
    accepts_clients: Event = field(default_factory=Event)
    """Set once the outcome of setup is published; clients that connect earlier wait for it."""

    def session_env(self) -> dict[str, str]:
        """Environment variables that let a local process use `j` against this lease's session.

        Uses the dedicated hook socket when there is one, falling back to the main socket.
        """
        return {
            JUMPSTARTER_HOST: str(self.hook_socket_path or self.socket_path),
            JMP_DRIVERS_ALLOW: "UNSAFE",  # Allow all drivers for local access
            "LEASE_NAME": self.key.name,
            "CLIENT_NAME": self.client_name,
        }
