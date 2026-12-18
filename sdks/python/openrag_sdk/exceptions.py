"""OpenRAG SDK exceptions."""


class OpenRAGError(Exception):
    """Base exception for OpenRAG SDK."""

    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        *,
        connection_id: str | None = None,
    ):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        # Set when a 409 names the connection that already exists.
        self.connection_id = connection_id


class AuthenticationError(OpenRAGError):
    """Raised when API key is invalid or missing."""

    pass


class RateLimitError(OpenRAGError):
    """Raised when rate limit is exceeded."""

    pass


class NotFoundError(OpenRAGError):
    """Raised when a resource is not found."""

    pass


class ValidationError(OpenRAGError):
    """Raised when request validation fails."""

    pass


class ServerError(OpenRAGError):
    """Raised when server returns an error."""

    pass
