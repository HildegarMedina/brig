"""Errors intended to be displayed to users."""


class BrigError(Exception):
    """A recoverable application error."""


class PendingReferences(BrigError):
    """Starting would replace a running container with pending reference mounts."""


class PendingAgentUpdates(BrigError):
    """Shared agent updates would interrupt an existing session."""


class MissingNetwork(BrigError):
    """A project container still references a deleted Docker network."""


class NetworkExhausted(BrigError):
    """Docker cannot allocate a subnet for a new project network."""


class Cancelled(Exception):
    """The user cancelled an interactive flow."""


class IncompatibleSelection(BrigError):
    """Return to runtime/tool selection instead of abandoning the profile."""
