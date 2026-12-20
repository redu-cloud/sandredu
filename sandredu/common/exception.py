"""Exceptions shared by the control plane. Each carries the HTTP status the API maps it to.

The first line of a message is what every caller reads: the API's answer (`detail`) and a failed build's `fault`
carry that line only (`sandredu/api/app.py`, `_error_parts`; `sandredu/common/faults.py`). What only operators should
read, such as the name of a host, goes in `details`, the lines after it: the API logs them under the request id, and a
failed build keeps them in its `fault_details`, which admins read (proposal P30, docs/decisions.md)."""


class SandreduException(Exception):
    code = 500
    message = "An unknown error occurred"

    def __init__(self, message=None, *, details=None, **kwargs):
        self.kwargs = kwargs
        if message is None:
            try:
                message = self.message % kwargs
            except (KeyError, TypeError):
                message = self.message
            if details:
                # after the line callers read; oslo.messaging rebuilds the error from its whole message (its args),
                # so the lines cross RPC as they are
                message = f"{message}\n{details}"
        super().__init__(message)


class NotFound(SandreduException):
    code = 404
    message = "Resource could not be found"


class SandboxNotFound(NotFound):
    message = "Sandbox %(id)s could not be found"


class TemplateNotFound(NotFound):
    message = "Template %(id)s could not be found"


class SnapshotNotFound(NotFound):
    message = "Snapshot %(id)s could not be found"


class NotImplementedYet(SandreduException):
    code = 501
    message = "Not implemented: %(reason)s"


class Invalid(SandreduException):
    code = 400
    message = "Invalid request: %(reason)s"


class Conflict(SandreduException):
    code = 409
    message = "Conflict: %(reason)s"


class SandboxDestroyed(Conflict):
    """The sandbox was destroyed before or while its VM started (a delete during a build). Defined here, in a module
    oslo.messaging may rebuild exceptions from, so it reaches the API as a 409, not as an unknown RemoteError."""
    message = "Conflict: sandbox %(id)s was destroyed %(when)s it started"


class Forbidden(SandreduException):
    code = 403
    message = "Forbidden: %(reason)s"


class Denied(Forbidden):
    """A sandbox rule refused the operation (the event log has the details)."""
    message = "Denied by rule %(rule)s: %(reason)s"


class QuotaExceeded(SandreduException):
    code = 413
    message = "Quota exceeded: %(reason)s"


class TooManyRequests(SandreduException):
    code = 429
    message = "Too many requests: %(reason)s"


class ResizeIncomplete(SandreduException):
    """The guest did not reach the size a resize asked for (docs/elastic.md); the sandbox keeps the size reached."""
    code = 502
    message = "The guest did not reach the size asked for: %(reason)s"


class NoValidHost(SandreduException):
    code = 503
    message = "No host can run this sandbox: %(reason)s"


class SandboxMoving(SandreduException):
    """The sandbox moves to another host now (decision D26): a call that needs it answers 503 with code `moving` until
    the move ends, in seconds to minutes, as a save's `saved` does."""
    code = 503
    message = "Sandbox %(id)s is moving to another host: try again in a moment"


class AgentUnavailable(SandreduException):
    code = 503
    message = "The sandbox's host agent did not answer: %(reason)s"


class AttachRefused(SandreduException):
    """A warm VM could not be moved onto the network its create named, and nothing on its host was changed: Neutron
    refused or failed the port, or its interface could not be made, and what was made is gone again. The API gives
    the VM back to the warm set and takes the cold path (docs/warm-networks.md, section 5). Defined here, in a module
    oslo.messaging may rebuild exceptions from, so it reaches the API as itself."""
    code = 503
    message = "The warm VM could not be moved onto the network: %(reason)s"


class MoveFailed(SandreduException):
    """A warm VM's move onto the network its create named failed after its namespace was touched (the conntrack flush,
    the owner process's new deny list exception): the API deletes the VM and takes the cold path, or answers a create
    on the owner's own port with this (docs/warm-networks.md, section 5). Its first line is fixed text; what operators
    need (a namespace, an errno) goes in `details`. Defined here, in a module oslo.messaging may rebuild exceptions
    from, so it reaches the API as itself."""
    code = 500
    message = "The sandbox could not be set up on the network its create named: %(reason)s"


class HostMisconfigured(SandreduException):
    """The host or the cloud lacks something sandredu needs (docs/install/manual.md, Requirements): an unsupported
    network backend, a network without IPv4, a port Neutron could not bind. Said at once instead of a VM that starts
    without a working network."""
    code = 503
    message = "The sandbox host is not set up for sandredu: %(reason)s"
