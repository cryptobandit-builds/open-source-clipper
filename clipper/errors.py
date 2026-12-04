"""Exception types shared by the pipeline and the provider/integration modules."""
from __future__ import annotations


class ClipperError(RuntimeError):
    """A user-facing pipeline failure (bad input, missing tool, etc.)."""


class ClipPlanValidationError(ValueError):
    """Raised when a clip plan violates a hard pre-render policy gate."""


class HTTPRequestError(ClipperError):
    """An outbound HTTP call failed. ``status`` is None for network errors."""

    def __init__(self, message: str, *, status: int | None = None, body: str = "", url: str = ""):
        super().__init__(message)
        self.status = status
        self.body = body
        self.url = url


class ModelUnavailableError(HTTPRequestError):
    """The provider rejected the model ID (unknown model, wrong region, no access)."""
