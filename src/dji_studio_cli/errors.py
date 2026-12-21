from __future__ import annotations

EXIT_OK = 0
EXIT_INPUT = 2
EXIT_UNSUPPORTED = 3
EXIT_EXPORT = 4
EXIT_TIMEOUT = 5
EXIT_VALIDATION = 6
EXIT_PARTIAL = 7


class CliError(Exception):
    """An expected failure with a stable public exit code and error code."""

    def __init__(self, exit_code: int, error_code: str, message: str, **details):
        super().__init__(message)
        self.exit_code = exit_code
        self.error_code = error_code
        self.message = message
        self.details = details

    def as_error(self) -> dict:
        result = {"code": self.error_code, "message": self.message}
        if self.details:
            result["details"] = self.details
        return result

