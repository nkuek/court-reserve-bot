"""The API's error type and the contract's error codes."""

STATUS = {
    "bad_request": 400,
    "unauthorized": 401,
    "not_found": 404,
    "quiet_window": 409,
    "busy": 409,
    "internal": 500,
    "upstream": 502,
    "unavailable": 503,
    "timeout": 504,
}


class ApiError(Exception):
    """A refusal the server turns into {error, message} with the code's status."""

    def __init__(self, code: str, message: str, retry_at: str | None = None):
        super().__init__(message)
        self.code, self.message, self.retry_at = code, message, retry_at
        self.status = STATUS[code]

    def body(self) -> dict:
        out = {"error": self.code, "message": self.message}
        if self.retry_at is not None:
            out["retry_at"] = self.retry_at
        return out
