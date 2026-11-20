"""Exception types for the port. Part of the contract: do not add, rename or re-parent."""
from __future__ import annotations

__all__ = [
    "DeskBuddyError",
    "ConfigError",
    "TransportError",
    "BoardNotFound",
    "HardwareAttentionNeeded",
    "ArtError",
    "ArtFormatError",
    "ArtBudgetExceeded",
    "ServiceError",
    "HookInstallError",
]


class DeskBuddyError(Exception):
    """Base of every error the port raises on purpose. The message is written for the user."""


class ConfigError(DeskBuddyError):
    """A YAML or JSON config file is missing, unreadable, or has a wrong or missing value.

    The message names the file and the dotted key (for example "display.width").
    """


class TransportError(DeskBuddyError):
    """The link to the board could not be opened, or failed while reading or writing."""


class BoardNotFound(TransportError):
    """No serial port matched the board. `ports` lists what was seen, for the user to read."""

    def __init__(self, message: str, ports: tuple[object, ...] = ()) -> None:
        super().__init__(message)
        self.ports = ports


class HardwareAttentionNeeded(DeskBuddyError):
    """The tool cannot go on until the person does something physical.

    `instruction` is the exact thing to do (plug in, hold BOOT, try another port). Tools show
    it and stop; they do not loop.
    """

    def __init__(self, message: str, instruction: str) -> None:
        super().__init__(message)
        self.instruction = instruction


class ArtError(DeskBuddyError):
    """Something is wrong with the art sources, manifest or mood mapping."""


class ArtFormatError(ArtError):
    """A baked blob does not follow the LUMP v3 format or breaks a firmware limit."""


class ArtBudgetExceeded(ArtError):
    """The baked blob is larger than the budget, at every allowed palette size.

    `actual_bytes` is the smallest size reached, `budget_bytes` the limit from display.yaml.
    """

    def __init__(self, message: str, actual_bytes: int, budget_bytes: int) -> None:
        super().__init__(message)
        self.actual_bytes = actual_bytes
        self.budget_bytes = budget_bytes

    @property
    def over_by(self) -> int:
        return self.actual_bytes - self.budget_bytes


class ServiceError(DeskBuddyError):
    """Installing, removing, starting or stopping the background bridge failed."""


class HookInstallError(DeskBuddyError):
    """settings.json could not be read, backed up, or written. Nothing was changed."""
