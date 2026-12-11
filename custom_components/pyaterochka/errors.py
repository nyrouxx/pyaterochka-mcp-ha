from __future__ import annotations


class PyaterochkaError(Exception):
    """Base error returned to an MCP caller."""


class PyaterochkaConfigError(PyaterochkaError):
    """The local configuration is missing or incomplete."""


class PyaterochkaAuthError(PyaterochkaError):
    """The X5 ID session is missing, stale, or blocked."""


class PyaterochkaApiError(PyaterochkaError):
    """The private upstream API returned an error."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class DeliverySetupError(PyaterochkaConfigError):
    """The account's delivery address or store could not be selected."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


class PyaterochkaAmbiguousMutationError(PyaterochkaApiError):
    """A cart write may have succeeded although its response failed."""


class EndpointNotConfiguredError(PyaterochkaConfigError):
    """A required API operation is not configured."""
