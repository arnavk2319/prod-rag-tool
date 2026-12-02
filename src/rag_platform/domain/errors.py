"""Typed application errors; each maps to one HTTP status and one stable contract code."""


class AppError(Exception):
    status_code = 500
    code = "internal_error"

    def __init__(
        self,
        message: str = "",
        *,
        retry_after: int | None = None,
        details: dict[str, object] | None = None,
    ) -> None:
        super().__init__(message or self.code)
        self.message = message or self.code
        self.retry_after = retry_after  # seconds; emitted as Retry-After on 429
        self.details = details


class ValidationFailed(AppError):
    status_code = 422
    code = "validation_failed"


class Unauthenticated(AppError):
    status_code = 401
    code = "unauthenticated"


class Forbidden(AppError):
    status_code = 403
    code = "forbidden"


class NotFound(AppError):
    status_code = 404
    code = "not_found"


class Conflict(AppError):
    status_code = 409
    code = "conflict"


class PayloadTooLarge(AppError):
    status_code = 413
    code = "payload_too_large"


class RateLimited(AppError):
    status_code = 429
    code = "rate_limited"


class UpstreamUnavailable(AppError):
    status_code = 503
    code = "dependency_unavailable"


class UpstreamTimeout(AppError):
    status_code = 504
    code = "dependency_unavailable"


class RetrievalUnavailable(UpstreamUnavailable):
    """Retrieval cannot run safely (flag `retrieval_unavailable`); never a quiet quality drop."""

    def __init__(self, reason: str, *, retry_after: int | None = None) -> None:
        super().__init__(
            "retrieval_unavailable",
            retry_after=retry_after,
            details={"flag": "retrieval_unavailable", "reason": reason},
        )
        self.reason = reason


class EmbedderUnavailable(RetrievalUnavailable):
    """The embedding or rerank model cannot load (missing cache while offline, bad install)."""

    def __init__(self) -> None:
        super().__init__("embedder_unavailable", retry_after=30)


class EmbedderMismatch(RetrievalUnavailable):
    """The query embedder differs from the active index version's embedder (other vector space)."""

    def __init__(self) -> None:
        super().__init__("embedder_mismatch")


class Internal(AppError):
    status_code = 500
    code = "internal_error"
